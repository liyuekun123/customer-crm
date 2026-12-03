"""M716: read-only per-mailbox signed IMAP and review-queue health projector.

No IMAP/SMTP traffic, no credential or full-message output, no business writes.
Pass a read-only SQLite connection from the production CLI. A healthy last
poll does not prove a new customer reply has arrived or matched a thread.
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path

import multi_sales_imap_attestation_m710 as SIGN
import multi_sales_inbound_review as REVIEW

UTC=dt.timezone.utc
STREAMS=("replies","bounces")


def _age_seconds(timestamp, now):
    try:
        observed=dt.datetime.fromisoformat(str(timestamp or "").replace("Z","+00:00"))
        if observed.tzinfo is None:
            return None
        delta=(now-observed.astimezone(UTC)).total_seconds()
        return round(delta) if -120<=delta<=365*24*3600 else None
    except (TypeError,ValueError,OverflowError):
        return None


def audit(conn:sqlite3.Connection,*,accounts:dict[str,str],
          key_file:Path,alex_account_id:str,activation_marker:Path,
           now:dt.datetime|None=None,stale_after_seconds:int=900,
           require_legacy_handoff:bool=True)->dict:
    if now is None:now=dt.datetime.now(UTC)
    if now.tzinfo is None:raise ValueError("now must be timezone aware")
    if not 120<=stale_after_seconds<=86400:
        raise ValueError("invalid signed mailbox heartbeat threshold")
    now=now.astimezone(UTC)
    findings=[]
    accounts_report={}
    key_file=Path(key_file)
    for label,account_id in accounts.items():
        rows=conn.execute(
            """SELECT a.address_normalized,a.verification_status,p.status,
                      COUNT(u.id)
               FROM channel_accounts a
               JOIN mailbox_transport_profiles p ON p.mailbox_account_id=a.id
               LEFT JOIN user_channel_bindings b
                 ON b.account_id=a.id AND b.active=1 AND b.permission='owner'
               LEFT JOIN crm_users u
                 ON u.id=b.user_id AND u.status='active'
                AND u.role IN ('admin','sales')
               WHERE a.id=? AND a.company_id='LANJING' AND a.channel='email'
               GROUP BY a.id,a.address_normalized,a.verification_status,p.status""",(account_id,),
        ).fetchall()
        valid_owner=(len(rows)==1 and rows[0][1]=="verified"
                     and rows[0][2]=="ready" and rows[0][3]==1)
        if not valid_owner:findings.append(f"{label}_mailbox_identity_or_owner_invalid")
        try:
            pin=SIGN.load_pin(str(key_file),account_id)
            required=SIGN.signing_required(str(key_file),account_id)
            key_id=SIGN.key_id(pin) if pin else None
        except (OSError,ValueError,TypeError) as exc:
            pin=None;required=False;key_id=None
            findings.append(f"{label}_public_policy_invalid")
        if not required or not pin:
            findings.append(f"{label}_strict_signature_not_required")
        state={}
        for stream in STREAMS:
            cur=conn.execute(
                """SELECT uidvalidity,last_uid,last_sync_at FROM
                   email_account_sync_cursors
                   WHERE account_id=? AND stream=? AND folder='INBOX'""",
                (account_id,stream),
            ).fetchone()
            lease=conn.execute(
                """SELECT last_run_at,last_result_json,last_error FROM
                   email_account_sync_leases
                   WHERE account_id=? AND stream=? AND folder='INBOX'""",
                (account_id,stream),
            ).fetchone()
            completed=conn.execute(
                """SELECT status,finished_at,checked,applied,quarantined
                   FROM email_account_sync_runs
                   WHERE account_id=? AND stream=? AND folder='INBOX'
                   ORDER BY finished_at DESC,id DESC LIMIT 1""",
                (account_id,stream),
            ).fetchone()
            try:result=json.loads(lease[1] or "{}") if lease else {}
            except (ValueError,TypeError):result={}
            elapsed=_age_seconds(lease[0],now) if lease else None
            signed=(result.get("attestation_verified") is True
                    and result.get("attestation_key_id")==key_id
                    and result.get("ok") is True)
            success=bool(
                valid_owner and cur and cur[0]
                and int(cur[1])>=0 and pin and required
                and signed and completed and completed[0]=="complete"
                and not (lease[2] if lease else None)
                and elapsed is not None
                and elapsed<=stale_after_seconds)
            if not success:
                findings.append(f"{label}_{stream}_signed_worker_not_recently_healthy")
            state[stream]={
                "healthy":success,
                "cursor_generation_present":bool(cur and cur[0]),
                "last_uid":int(cur[1]) if cur else None,
                "last_scan_seconds_ago":elapsed,
                "last_scan_signed":signed,
                "latest_run_status":completed[0] if completed else None,
                "last_scan_checked":int(completed[2]) if completed else None,
                "last_scan_applied":int(completed[3]) if completed else None,
                "last_scan_quarantined":int(completed[4]) if completed else None,
                "latest_error_present":bool(lease and lease[2]),
            }
        review={
            "pending_total":0,
            "pending_actionable":0,
            "retained_non_target":0,
            "pending_without_assignee":0,
            "actionable_without_assignee":0,
            "pending_with_stored_signed_receipt_proof":0,
        }
        for row in conn.execute(
            """SELECT stream,evidence_json,assigned_user_id FROM
               email_account_inbound_review
               WHERE account_id=? AND status='needs_review'""",(account_id,),
        ):
            review["pending_total"]+=1
            if row[2] is None:review["pending_without_assignee"]+=1
            try:record=json.loads(row[1] or "{}")
            except (TypeError,ValueError):record={}
            proof=record.get("_imap_receipt_proof")
            if (isinstance(proof,dict) and proof.get("verified") is True
                and proof.get("version")==SIGN.VERSION
                and proof.get("key_id")==key_id):
                # This is evidence stored when ingest verified the receipt;
                # do not claim that the old stored signature was re-verified.
                review["pending_with_stored_signed_receipt_proof"]+=1
            if REVIEW.is_non_target_evidence(conn,account_id,row[0],record):
                review["retained_non_target"]+=1
            else:
                review["pending_actionable"]+=1
                if row[2] is None:review["actionable_without_assignee"]+=1
        accounts_report[label]={
            "account_id":account_id,"verified_unique_owner":valid_owner,
            "mandatory_signed_scans":bool(pin and required),
            "expected_public_key_id":key_id,
            "streams":state,"review":review,
        }
    marker=Path(activation_marker)
    try:marker_valid=marker.read_text(encoding="utf-8").strip()=="m715-alex-4192-signed-v1"
    except OSError:marker_valid=False
    if require_legacy_handoff and not marker_valid:
        findings.append("alex_cutover_marker_missing_or_invalid")
    alex_state=accounts_report.get("Alex",{}).get("streams",{})
    old={}
    for stream in STREAMS if require_legacy_handoff else ():
        row=conn.execute(
            """SELECT uidvalidity,last_uid,last_sync_at FROM email_sync_state
               WHERE scope=? AND folder='INBOX'""",
            (f"{stream}:INBOX:alex@lanjingchemical.com",),
        ).fetchone()
        new=conn.execute(
            """SELECT uidvalidity,last_uid FROM email_account_sync_cursors
               WHERE account_id=? AND stream=? AND folder='INBOX'""",
            (alex_account_id,stream),
        ).fetchone()
        matched=bool(
            row and new and row[0] and str(row[0])==str(new[0])
            and int(new[1])>=int(row[1]))
        if not matched:findings.append(f"Alex_{stream}_old_new_generation_or_position_conflict")
        old[stream]={"legacy_uid":int(row[1]) if row else None,
                     "old_generation_matches_new":matched}
    return {
        "read_only":True,"healthy":not findings,
        "checked_at_utc":now.isoformat(timespec="seconds"),
        "account_health":accounts_report,
        "alex_cutover_marker_valid":marker_valid if require_legacy_handoff else None,
        "alex_legacy_frozen_cursor_comparison":old,
        "findings":sorted(set(findings)),
        "does_not_prove_a_new_buyer_reply":True,
        "writes_performed":False,
    }
