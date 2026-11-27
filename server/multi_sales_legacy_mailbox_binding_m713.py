"""M713: one-time, evidence-gated registration of a physically live legacy IMAP.

Only the exact mailbox already authenticated by the existing 4192 service
may be registered in the formal CRM account registry. Neither SMTP, legacy
pollers, account worker, signed-required policy, nor email_outbox is changed.
No real IMAP/SMTP requests are made: only the local service /health is read.
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import uuid
from zoneinfo import ZoneInfo

import httpx

MAILBOX="alex@lanjingchemical.com"
ENDPOINT="http://127.0.0.1:4192"
GENERATION_STREAMS=("replies","bounces")
SHANGHAI=ZoneInfo("Asia/Shanghai")


class LegacyBindingRefused(RuntimeError):
    pass


def health_probe(*, transport=None):
    """Service identity check is separate from the historical IMAP evidence."""
    try:
        with httpx.Client(trust_env=False,timeout=5,transport=transport) as client:
            response=client.get(ENDPOINT+"/health")
            response.raise_for_status()
            status=response.json()
    except (httpx.HTTPError,ValueError,TypeError) as exc:
        raise LegacyBindingRefused("Physical legacy mailbox service unavailable") from exc
    if (status.get("ok") is not True
            or status.get("service")!="lanjing-email"
            or status.get("company_id")!="LANJING"
            or str(status.get("mailbox_id") or "").lower()!=MAILBOX
            or status.get("outbound_enabled") is not True
            or status.get("read_only") is not False
            or status.get("scheduler_running") is not True):
        raise LegacyBindingRefused("Physical mailbox identity or status mismatch")
    return {"verified_bridge_identity":True,"mailbox":MAILBOX,"endpoint":ENDPOINT}


def _current_record(conn:sqlite3.Connection,*,now:dt.datetime|None=None):
    """Require fresh successful *existing* sync history, not just HTTP 200."""
    now=now or dt.datetime.now(SHANGHAI)
    rows=conn.execute(
        """SELECT c.id,c.enabled,c.verification_status,b.user_id,
                  u.role,u.status,b.permission,b.active,
                  p.status,p.transport_key
           FROM channel_accounts c
           JOIN user_channel_bindings b ON b.account_id=c.id
           JOIN crm_users u ON u.id=b.user_id
           LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
           WHERE c.company_id='LANJING' AND c.channel='email'
             AND c.address_normalized=?""",(MAILBOX,),
    ).fetchall()
    if (len(rows)!=1 or rows[0][1]!=0
            or rows[0][4] not in ("admin","sales")
            or rows[0][5]!="active" or rows[0][6]!="owner"
            or rows[0][7]!=1):
        raise LegacyBindingRefused("Legacy account lacks a unique active formal owner")
    row=rows[0]
    account=str(row[0])
    count=conn.execute(
        """SELECT count(*) FROM user_channel_bindings b JOIN crm_users u
             ON u.id=b.user_id
           WHERE b.account_id=? AND b.active=1 AND b.permission='owner'
             AND u.status='active'""",(account,),
    ).fetchone()[0]
    if count!=1:
        raise LegacyBindingRefused("Conflicting physical mailbox owner")
    if conn.execute(
        """SELECT 1 FROM mailbox_transport_profiles
           WHERE transport_key=? AND mailbox_account_id<>? LIMIT 1""",
        (ENDPOINT,account),
    ).fetchone():
        raise LegacyBindingRefused("4192 already assigned to another email account")
    ready=(row[2]=="verified" and row[8]=="ready" and row[9]==ENDPOINT)
    untouched=(row[2]=="legacy_unverified" and row[8] is None and row[9] is None)
    if not (ready or untouched):
        raise LegacyBindingRefused("Legacy registry changed; refuse silent overwrite")
    generation=None
    latest=[]
    for stream in GENERATION_STREAMS:
        row_state=conn.execute(
            """SELECT uidvalidity,last_uid,last_sync_at,last_error
               FROM email_sync_state WHERE scope=? AND folder='INBOX'""",
            (f"{stream}:INBOX:{MAILBOX}",),
        ).fetchone()
        if not row_state or not row_state[0] or row_state[3]:
            raise LegacyBindingRefused("Existing IMAP scan has no healthy evidence")
        if generation is not None and str(row_state[0])!=generation:
            raise LegacyBindingRefused("Legacy reply/bounce UIDVALIDITY mismatch")
        generation=str(row_state[0])
        if int(row_state[1])<0:
            raise LegacyBindingRefused("Legacy cursor invalid")
        try:
            synced=dt.datetime.strptime(str(row_state[2]),"%Y-%m-%d %H:%M:%S").replace(tzinfo=SHANGHAI)
        except (ValueError,TypeError):
            raise LegacyBindingRefused("Legacy mailbox scan timestamp invalid") from None
        delta=(now-synced).total_seconds()
        if delta < -120 or delta>3600:
            raise LegacyBindingRefused("Existing authenticated IMAP evidence is stale")
        latest.append({"stream":stream,"generation":generation,
                       "last_uid":int(row_state[1]),"last_sync_at":str(row_state[2])})
    return {"account_id":account,"owner_user_id":str(row[3]),
            "already_registered":ready,"legacy_sync_evidence":latest}


def inspect(conn:sqlite3.Connection,*,transport=None,now=None):
    bridge=health_probe(transport=transport)
    current=_current_record(conn,now=now)
    return {"ok":True,**bridge,**current,
            "inbound_only_registration":True,"outbound_flag_will_remain_disabled":True,
            "signed_service_enabled":False,"personal_worker_enabled":False,
            "writes_performed":False}


def activate(conn:sqlite3.Connection,*,actor_user_id:str,
             transport=None,now=None):
    """One reversible registry transition, under caller-owned transaction.

    This function is never called by an automatic worker. It refuses a
    different administrator and never grants new SMTP approval or sends.
    """
    status=inspect(conn,transport=transport,now=now)
    owner=status["owner_user_id"]
    if actor_user_id!=owner:
        raise LegacyBindingRefused("Only current mailbox owner may authorize registration")
    actor=conn.execute(
        "SELECT role,status FROM crm_users WHERE id=?",(actor_user_id,),
    ).fetchone()
    if not actor or actor[0]!="admin" or actor[1]!="active":
        raise LegacyBindingRefused("Active CRM admin authorization missing")
    if status["already_registered"]:
        return {"ok":True,"already_bound":True,"account_id":status["account_id"],
                "outbound_enabled":False,"worker_started":False}
    account=status["account_id"]
    stamp=(now or dt.datetime.now(SHANGHAI)).strftime("%Y-%m-%d %H:%M:%S")
    change=conn.execute(
        """UPDATE channel_accounts
           SET verification_status='verified',health_status='healthy',
               verified_at=?
           WHERE id=? AND enabled=0 AND verification_status='legacy_unverified'""",
        (stamp,account),
    ).rowcount
    if change!=1:
        raise LegacyBindingRefused("Concurrent legacy mailbox registry change")
    conn.execute(
        """INSERT INTO mailbox_transport_profiles(
            mailbox_account_id,provider_type,imap_host,imap_port,
            smtp_host,smtp_port,transport_key,status,version)
           VALUES(?,'email_mcp','imap.hostinger.com',993,
                  'smtp.hostinger.com',465,?,'ready',1)""",
        (account,ENDPOINT),
    )
    conn.execute(
        """INSERT INTO crm_sales_onboarding_audit(
            id,actor_user_id,subject_user_id,mailbox_account_id,
            event_type,details_json)
           VALUES(?,?,?,?,?,?)""",
        (uuid.uuid4().hex,actor_user_id,owner,account,
         "legacy_physical_imap_identity_verified",
         json.dumps({
            "endpoint":ENDPOINT,"mailbox":MAILBOX,
            "inbound_only":True,"new_outbound_grant":False,
            "personal_worker_started":False,
            "legacy_cursor_generation":status["legacy_sync_evidence"][0]["generation"]
         },sort_keys=True)),
    )
    return {"ok":True,"already_bound":False,"account_id":account,
            "outbound_enabled":False,"worker_started":False}
