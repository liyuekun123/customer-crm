"""M715: stopped-service, two-stream legacy IMAP cursor transfer.

The old CRM must be completely UNLOADED from launchd before this operation.
Only the two *new* account cursors are written; the old legacy sync state and
every customer/mail record remain untouched. A crash after cursor creation
keeps legacy scanning frozen by the M715 durable-cursor guard. Physical
IMAP, email content and SMTP are never read by this tool.

Do not invoke apply or resume on production without the owner's explicit
backup decision for this potentially irreversible production checkpoint.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from zoneinfo import ZoneInfo

import multi_sales_imap_attestation_m710 as SIGN

ACCOUNT="mail_alex_lanjing"
MAIL="alex@lanjingchemical.com"
ENDPOINT="http://127.0.0.1:4192"
STREAMS=("replies","bounces")
MARKER_TEXT="m715-alex-4192-signed-v1"
SHANGHAI=ZoneInfo("Asia/Shanghai")


class HandoffRefused(RuntimeError):
    pass


def _instant(value,now):
    try:
        stamp=dt.datetime.strptime(
            str(value or ""),"%Y-%m-%d %H:%M:%S").replace(tzinfo=SHANGHAI)
    except (ValueError,TypeError) as exc:
        raise HandoffRefused("Invalid legacy IMAP sync time") from exc
    delta=(now-stamp).total_seconds()
    if delta < -120 or delta > 1800:
        raise HandoffRefused("Legacy IMAP sync evidence is stale or in the future")


def _snapshot(conn:sqlite3.Connection,now=None):
    now=now or dt.datetime.now(SHANGHAI)
    if conn.execute("PRAGMA quick_check").fetchone()[0]!="ok":
        raise HandoffRefused("Formal CRM database integrity check failed")
    rows=conn.execute(
        """SELECT c.id,c.address_normalized,c.enabled,c.verification_status,
             p.status,p.transport_key,b.user_id,u.role
           FROM channel_accounts c
           JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
           JOIN user_channel_bindings b ON b.account_id=c.id
           JOIN crm_users u ON u.id=b.user_id
           WHERE c.id=? AND c.company_id='LANJING' AND c.channel='email'
             AND b.active=1 AND b.permission='owner' AND u.status='active'""",
        (ACCOUNT,),
    ).fetchall()
    if (len(rows)!=1 or rows[0][1]!=MAIL or rows[0][3]!="verified"
            or rows[0][4]!="ready" or rows[0][5]!=ENDPOINT
            or rows[0][7] not in ("admin","sales")):
        raise HandoffRefused("Alex physical mailbox or unique owner invalid")
    other_owners=conn.execute(
        """SELECT count(*) FROM user_channel_bindings b JOIN crm_users u
           ON u.id=b.user_id
           WHERE b.account_id=? AND b.active=1 AND b.permission='owner'
             AND u.status='active'""",
        (ACCOUNT,),
    ).fetchone()[0]
    if other_owners!=1:
        raise HandoffRefused("More than one active Alex mailbox owner")
    import database_access as DB_ACCESS
    active=conn.execute(
        DB_ACCESS.sql_for(
            conn,
            sqlite="""SELECT count(*) FROM email_account_sync_leases
               WHERE lease_token IS NOT NULL
                 AND lease_expires_at>strftime('%s','now')""",
            pg="""SELECT count(*) FROM email_account_sync_leases
               WHERE lease_token IS NOT NULL
                 AND lease_expires_at>CAST(EXTRACT(EPOCH FROM NOW()) AS BIGINT)""",
        )
    ).fetchone()[0]
    if active:
        raise HandoffRefused("Personal inbound worker lease still active")
    if conn.execute(
        """SELECT 1 FROM email_account_sync_cursors
           WHERE account_id=? LIMIT 1""",(ACCOUNT,),
    ).fetchone():
        raise HandoffRefused("Alex personal cursor already exists; no reseeding")
    result={}
    generation=None
    for stream in STREAMS:
        state=conn.execute(
            """SELECT uidvalidity,last_uid,last_sync_at,last_error
               FROM email_sync_state WHERE scope=? AND folder='INBOX'""",
            (f"{stream}:INBOX:{MAIL}",),
        ).fetchone()
        if not state or not state[0] or state[3]:
            raise HandoffRefused("Legacy IMAP stream has no valid healthy cursor")
        if generation is not None and str(state[0])!=generation:
            raise HandoffRefused("Legacy IMAP streams have different UIDVALIDITY")
        generation=str(state[0])
        uid=int(state[1])
        if uid<0 or len(generation)>128:
            raise HandoffRefused("Legacy IMAP cursor value invalid")
        _instant(state[2],now)
        result[stream]={"uidvalidity":generation,"last_uid":uid,
                        "last_sync_at":str(state[2])}
    return {"account_id":ACCOUNT,"owner_user_id":rows[0][6],
            "folder":"INBOX","streams":result,"uidvalidity":generation,
            "existing_account_cursors":0,"active_leases":0}


def _policy(path:Path,*,require_alex:bool=False):
    try:
        record=json.loads(path.read_text(encoding="utf-8"))
    except (OSError,ValueError,TypeError) as exc:
        raise HandoffRefused("Trusted IMAP public key file unavailable") from exc
    if (record.get("version")!=SIGN.VERSION
       or not isinstance(record.get("accounts"),dict)
       or not isinstance(record.get("required_accounts"),list)
       or not all(isinstance(a,str) for a in record["required_accounts"])
       or len(set(record["required_accounts"]))!=len(record["required_accounts"])):
        raise HandoffRefused("Public signing policy invalid")
    accounts=record["accounts"]
    required=record["required_accounts"]
    if not accounts.get(ACCOUNT) or not SIGN.load_pin(path,ACCOUNT):
        raise HandoffRefused("Alex physical Ed25519 public key not pinned")
    # Do not drop an existing employee from required_accounts when adding Alex.
    if not required or any(account not in accounts for account in required):
        raise HandoffRefused("Existing mandatory signed mailboxes not pinned")
    if require_alex and ACCOUNT not in required:
        raise HandoffRefused("Alex signature not mandatory after handoff")
    return record


def inspect(conn,*,pin_path:Path,marker_path:Path,now=None,
            physical_signing_ready:bool):
    snapshot=_snapshot(conn,now)
    policy=_policy(pin_path)
    if not physical_signing_ready:
        raise HandoffRefused("4192 physical signing readiness not established")
    if marker_path.exists():
        raise HandoffRefused("M715 activation marker already exists")
    return {**snapshot,"read_only":True,"ready_for_stopped_service_handoff":True,
            "existing_required_accounts":tuple(policy["required_accounts"]),
            "alex_signature_pin_id":SIGN.key_id(policy["accounts"][ACCOUNT]),
            "would_create_two_cursors":True,"would_require_alex_signature":True,
            "would_activate_new_worker":True}


def _atomic_text(path:Path,text:str):
    path.parent.mkdir(parents=True,exist_ok=True)
    temp=None
    try:
        with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",
                 dir=path.parent,prefix="."+path.name+".",
                 delete=False) as fd:
            temp=Path(fd.name)
            os.chmod(temp,0o600)
            fd.write(text)
            fd.flush()
            os.fsync(fd.fileno())
        os.replace(temp,path)
        temp=None
        # Durability matters: a power failure must not create cursors without
        # the corresponding required-public-key file still persisted.
        parent_fd=os.open(str(path.parent),os.O_RDONLY)
        try:os.fsync(parent_fd)
        finally:os.close(parent_fd)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _require_stopped(confirmed_stopped:bool,backup_decision_recorded:bool):
    if not confirmed_stopped:
        raise HandoffRefused("4180 launchd job must be completely unloaded")
    if not backup_decision_recorded:
        raise HandoffRefused("Owner's explicit backup decision required")


def apply_offline(conn,*,pin_path:Path,marker_path:Path,
                  confirmed_stopped:bool,backup_decision_recorded:bool,
                  physical_signing_ready:bool,now=None):
    """Commit both new cursors in ONE transaction while 4180 is unloaded."""
    _require_stopped(confirmed_stopped,backup_decision_recorded)
    snapshot=inspect(conn,pin_path=pin_path,marker_path=marker_path,
                     now=now,physical_signing_ready=physical_signing_ready)
    policy=_policy(pin_path)
    if ACCOUNT not in policy["required_accounts"]:
        policy["required_accounts"].append(ACCOUNT)
    # The public policy is durably installed FIRST. If cursor insertion
    # fails, legacy scanning can still run: no personal cursor/marker exists.
    _atomic_text(pin_path,json.dumps(policy,ensure_ascii=False,
                                     sort_keys=True,indent=2)+"\n")
    conn.execute("BEGIN IMMEDIATE")
    try:
        current=_snapshot(conn,now=now)
        if current["streams"]!=snapshot["streams"]:
            raise HandoffRefused("Legacy cursor changed during atomic handoff")
        for stream in STREAMS:
            state=current["streams"][stream]
            conn.execute(
                """INSERT INTO email_account_sync_cursors(
                   account_id,stream,folder,uidvalidity,last_uid,
                   last_sync_at,last_error,updated_at)
                   VALUES(?,?,?,?,?,?,NULL,CURRENT_TIMESTAMP)""",
                (ACCOUNT,stream,"INBOX",state["uidvalidity"],
                 state["last_uid"],state["last_sync_at"]),
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    # A crash here deliberately leaves legacy disabled via the durable
    # personal-cursor guard. Only a stopped-service resume may add marker.
    _atomic_text(marker_path,MARKER_TEXT+"\n")
    return {"ok":True,"account_id":ACCOUNT,
            "streams":current["streams"],"signed_required":True,
            "activation_marker_created":True,
            "legacy_cursors_unchanged":True}


def resume_marker_offline(conn,*,pin_path:Path,marker_path:Path,
                          confirmed_stopped:bool,backup_decision_recorded:bool,
                          physical_signing_ready:bool):
    """Repair only missing marker after DB commit, never rewind any UID."""
    _require_stopped(confirmed_stopped,backup_decision_recorded)
    if not physical_signing_ready:
        raise HandoffRefused("4192 physical signer not ready")
    _policy(pin_path,require_alex=True)
    if marker_path.exists():
        raise HandoffRefused("M715 activation marker already exists")
    rows=conn.execute(
        """SELECT stream,folder,uidvalidity,last_uid FROM
           email_account_sync_cursors WHERE account_id=?""",(ACCOUNT,),
    ).fetchall()
    if len(rows)!=2 or {r[0] for r in rows}!=set(STREAMS):
        raise HandoffRefused("Incomplete account cursor transfer")
    generation={str(r[2]) for r in rows}
    if len(generation)!=1 or any(r[1]!="INBOX" or int(r[3])<0 for r in rows):
        raise HandoffRefused("Recovered cursor generation or folder invalid")
    # Even after a crash, an existing per-account cursor is NOT overwritten.
    _atomic_text(marker_path,MARKER_TEXT+"\n")
    return {"ok":True,"marker_restored":True,"account_id":ACCOUNT,
            "cursor_rows_unchanged":2}
