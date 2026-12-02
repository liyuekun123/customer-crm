"""M6-05 opt-in, per-email-account inbound poller with a durable SQLite lease.

Never run the new ingestion path with only one enable flag. A lease is acquired
in a separate short transaction before any MCP call; after applying all
business effects, the worker verifies the lease and account ownership before
committing. A crashed owner is recoverable when the lease expires. Logs exclude
mail content. No customer research, AI generation or SMTP dispatch here.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import sqlite_connection_policy as SQLITE
import database_access as DB_ACCESS
import threading
import time
import uuid
from pathlib import Path
from contextlib import closing

import multi_sales_inbound_pipeline as PIPE
import multi_sales_inbound as INBOX
import multi_sales_mailbox as MAIL
import multi_sales_legacy_imap_cutover_m713 as CUTOVER
from db import get_conn

_streams = ("replies", "bounces")
_stop = threading.Event()
_thread: threading.Thread | None = None
_MAINTENANCE_HOLD = Path(__file__).resolve().parents[1] / "runtime/crm_inbound_release_hold_m716"


def maintenance_hold_active() -> bool:
    """M716: block NEW inbound leases while a controlled CRM release drains.

    The release tool creates this local marker before awaiting existing leases.
    It does not disable email sending or retroactively invalidate existing
    owner-scoped worker leases.
    """
    return _MAINTENANCE_HOLD.exists()


def native_account_allowlist() -> frozenset[str]:
    """Staged native rollout: exact current mailbox IDs, never a wildcard."""
    raw=os.environ.get("CRM_MULTI_INBOUND_ACCOUNT_IDS","")
    items=[x.strip() for x in raw.split(",") if x.strip()]
    if (not items or len(items)>16 or len(set(items))!=len(items)
            or not all(x.isascii() and x.startswith("mail_")
                       and 6<=len(x)<=110
                       and all(ch.isalnum() or ch in "_-" for ch in x)
                       for x in items)):
        return frozenset()
    return frozenset(items)


def enabled() -> bool:
    if not (os.environ.get("CRM_MULTI_INBOUND_APPLY_ENABLED")=="1"
            and os.environ.get("CRM_MULTI_INBOUND_WORKER_ENABLED")=="1"):
        return False
    if os.environ.get("CRM_MULTI_USER_AUTH")=="1":
        # Older isolated test mode stays isolated from the new native router.
        return True
    return bool(os.environ.get("CRM_MULTI_USER_AUTH")=="0"
                and os.environ.get("CRM_NATIVE_EMPLOYEE_ROUTING")=="1"
                and os.environ.get("CRM_ACTIVE_COMPANY")=="LANJING"
                and native_account_allowlist())


def selected_streams() -> tuple[str,...]:
    """Production can commission inbound replies independently from DSNs."""
    values=[x.strip() for x in os.environ.get(
        "CRM_MULTI_INBOUND_STREAMS","replies,bounces").split(",")]
    if (not values or len(values)>2 or len(set(values))!=len(values)
            or any(x not in ("replies","bounces") for x in values)):
        return ()
    return tuple(values)


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _acquire(conn_factory, owner: str, account: str, stream: str,
             folder: str, worker_id: str, seconds: int) -> tuple[str | None, str | None]:
    token = uuid.uuid4().hex
    conn = conn_factory()
    try:
        SQLITE.begin_write(conn)
        if maintenance_hold_active():
            conn.rollback()
            return None, "inbound_maintenance_hold"
        mailbox = MAIL.bound_mailbox(conn, owner, account)
        if (mailbox["verification_status"] != "verified"
                or mailbox["transport_status"] != "ready"):
            conn.rollback()
            return None, "mailbox_unavailable"
        if mailbox.get("permission") != "owner":
            conn.rollback()
            return None, "mailbox_not_owned"
        # More than one active owner cannot safely pick an attribution.
        count = conn.execute(
            """SELECT count(*) FROM user_channel_bindings b JOIN crm_users u ON u.id=b.user_id
               WHERE b.account_id=? AND b.permission='owner'
                 AND b.active=1 AND u.status='active'""",(account,)
        ).fetchone()[0]
        if count != 1:
            conn.rollback()
            return None, "mailbox_ownership_ambiguous"
        now = int(time.time())
        updated=DB_ACCESS.acquire_inbound_lease(conn,account=account,stream=stream,
            folder=folder,token=token,worker=worker_id,now=now,expires=now+seconds)
        conn.commit()
        return (token, None) if updated else (None, "already_running")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _finish(conn_factory, *, account: str, stream: str, folder: str,
            token: str, result: dict):
    conn = conn_factory()
    try:
        SQLITE.begin_write(conn)
        conn.execute(
            """UPDATE email_account_sync_leases
               SET lease_token=NULL,worker_id=NULL,lease_expires_at=0,
                   last_run_at=?,last_result_json=?,last_error=?
               WHERE account_id=? AND stream=? AND folder=? AND lease_token=?""",
            (_now(),json.dumps({k:result.get(k) for k in
              ("ok","checked","applied","quarantined","ignored","duplicates",
               "last_uid","attestation_verified","attestation_version",
               "attestation_key_id","attestation_issued_at",
               "attestation_scan_sha256")},
              ensure_ascii=False),str(result.get("error") or "")[:240] or None,
             account,stream,folder,token),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def run_one(*, owner_user_id: str, account_id: str, stream: str,
            folder: str = "INBOX", conn_factory=get_conn,
            transport=None, worker_id: str="account-inbox",
            lease_seconds: int=300, limit: int=25) -> dict:
    if not enabled():
        return {"ok":False,"status":"disabled","account_id":account_id,"stream":stream}
    if maintenance_hold_active():
        return {"ok":False,"status":"inbound_maintenance_hold",
                "account_id":account_id,"stream":stream}
    INBOX.scope(account_id,stream,folder)
    if (os.environ.get("CRM_MULTI_USER_AUTH")!="1"
            and account_id not in native_account_allowlist()):
        return {"ok":False,"status":"account_not_commissioned",
                "account_id":account_id,"stream":stream}
    if stream not in selected_streams():
        return {"ok":False,"status":"stream_not_commissioned",
                "account_id":account_id,"stream":stream}
    if (transport is None and
            os.environ.get("LANJING_4193_STEP4_INBOUND_TRANSPORT_ENABLED")=="1"):
        # Explicit per-account 4193 routing; never fall back to old Iris/Alex
        # on a signed IMAP failure. The existing lease and cutover fence remain.
        with closing(conn_factory()) as identity_conn:
            current=MAIL.bound_mailbox(identity_conn,owner_user_id,account_id)
            if current.get("endpoint")=="http://127.0.0.1:4193":
                import multi_sales_step3_http as STAGE3
                transport=STAGE3.Step3InboundTransport(
                    database=Path(os.environ.get("CRM_DB") or
                                  Path(__file__).resolve().parent/"data/lanjing_crm.db"))
    if not CUTOVER.permit_personal_worker(conn_factory,account_id):
        return {"ok":False,"status":"legacy_mailbox_cutover_not_ready",
                "account_id":account_id,"stream":stream}
    if not 60<=lease_seconds<=3600:
        raise ValueError("lease_seconds must be 60..3600")
    token,blocked = _acquire(conn_factory,owner_user_id,account_id,
                             stream,folder,worker_id,lease_seconds)
    if not token:
        return {"ok":False,"status":blocked,"account_id":account_id,"stream":stream}
    started=_now()
    result={"ok":False,"checked":0,"applied":0,"quarantined":0}
    conn=None
    try:
        conn=conn_factory()
        try:
            SQLITE.require_no_transaction(conn)
            result=PIPE.process_batch(conn,owner_user_id=owner_user_id,
                    account_id=account_id,stream=stream,folder=folder,
                    limit=min(25,max(1,int(limit))),transport=transport)
            if result.get("ok") and stream=="replies":
                result["recovered"]=PIPE.recover_signed_review_continuations(
                    conn,owner_user_id=owner_user_id,account_id=account_id,
                    stream=stream,folder=folder,signed_scan=result)
                result["applied"]+=result["recovered"]
            elif result.get("ok") and stream=="bounces":
                result["recovered"]=PIPE.recover_signed_review_bounces(
                    conn,owner_user_id=owner_user_id,account_id=account_id,
                    stream=stream,folder=folder,signed_scan=result)
                result["applied"]+=result["recovered"]
            # Verify original owner and token after the remote IMAP read and
            # before committing a single business effect or cursor advancement.
            current = conn.execute(
                """SELECT lease_token,lease_expires_at FROM email_account_sync_leases
                   WHERE account_id=? AND stream=? AND folder=?""",
                (account_id,stream,folder),
            ).fetchone()
            if not current or current[0]!=token or current[1]<=int(time.time()):
                raise RuntimeError("inbox_lease_expired_or_fenced")
            current_account=MAIL.bound_mailbox(conn,owner_user_id,account_id)
            if (current_account["verification_status"]!="verified"
                    or current_account["transport_status"]!="ready"):
                raise RuntimeError("inbox_account_disabled_during_processing")
            if current_account["permission"]!="owner":
                raise RuntimeError("inbox_account_owner_grant_revoked")
            owner_count=conn.execute("""SELECT count(*) FROM user_channel_bindings b
                JOIN crm_users u ON u.id=b.user_id
                WHERE b.account_id=? AND b.active=1 AND b.permission='owner'
                  AND u.status='active' AND u.role IN ('admin','sales')""",
                (account_id,)).fetchone()[0]
            if owner_count!=1:
                raise RuntimeError("inbox_account_owner_ambiguous_at_commit")
            conn.commit()
            result["status"]="complete" if result.get("ok") else "partial_error"
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
            conn=None
    except Exception as exc:
        result={"ok":False,"status":"error","checked":0,"applied":0,
                "quarantined":0,"error":f"{type(exc).__name__}: {exc}"[:240]}
    finally:
        # The status/audit log is independent of business ingestion commit.
        audit=None
        try:
            audit=conn_factory()
            SQLITE.begin_write(audit)
            audit.execute(
                """INSERT INTO email_account_sync_runs(
                   id,account_id,stream,folder,worker_id,started_at,
                   finished_at,status,checked,applied,quarantined,error_code)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (uuid.uuid4().hex,account_id,stream,folder,worker_id,started,
                 _now(),str(result.get("status") or "error"),
                 int(result.get("checked") or 0),
                 int(result.get("applied") or 0),
                 int(result.get("quarantined") or 0),
                 str(result.get("error") or "")[:160] or None),
            )
            audit.commit()
        finally:
            try:
                if audit is not None:
                    audit.close()
            finally:
                # Even an audit write failure must not strand this lease.
                _finish(conn_factory,account=account_id,stream=stream,
                        folder=folder,token=token,result=result)
    # Business analysis runs only AFTER the signed cursor and original CRM
    # matching/reply-task effects have committed. A provider failure can
    # never replay the IMAP UID or trigger a send as compensation.
    if (stream=='replies' and result.get('ok') and result.get('applied')
            and os.environ.get('LANJING_4193_STEP4_AUTO_REPLY_ANALYSIS_ENABLED')=='1'):
        try:
            import multi_sales_step4_business as STEP4
            result['step4_ai']=STEP4.analyze_account_pending(
                conn_factory,owner_user_id,account_id,limit=3)
        except Exception as exc:
            result['step4_ai']={'ok':False,'status':'analysis_deferred',
                'error_type':type(exc).__name__,'email_sent':False}
    return {"account_id":account_id,"stream":stream,**result}


def tick(*, conn_factory=get_conn, transport=None, max_accounts: int=8) -> list[dict]:
    """A tick only polls verified unique mailbox owners; one global company scan."""
    if not enabled() or maintenance_hold_active():
        return []
    streams=selected_streams()
    if not streams:return []
    allowlist=native_account_allowlist()
    native=os.environ.get("CRM_MULTI_USER_AUTH")!="1"
    conn=conn_factory()
    try:
        accounts=[tuple(row) for row in conn.execute(
            """SELECT c.id,b.user_id FROM channel_accounts c
               JOIN user_channel_bindings b ON b.account_id=c.id AND b.active=1
               JOIN crm_users u ON u.id=b.user_id AND u.status='active'
               JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
               WHERE c.company_id='LANJING' AND c.channel='email'
                 AND u.role IN ('admin','sales')
                 AND c.verification_status='verified'
                 AND p.status='ready' AND b.permission='owner'
                 AND (SELECT count(*) FROM user_channel_bindings b2
                      JOIN crm_users u2 ON u2.id=b2.user_id AND u2.status='active'
                      WHERE b2.account_id=c.id AND b2.active=1
                        AND b2.permission='owner')=1
               ORDER BY c.id LIMIT ?""",(min(25,max(1,max_accounts)),)
        )]
    finally:
        conn.close()
    results=[]
    for account,owner in accounts:
        if maintenance_hold_active():break
        if native and account not in allowlist:continue
        if not enabled() or _stop.is_set():
            break
        for stream in streams:
            if maintenance_hold_active():break
            if not enabled() or _stop.is_set():
                break
            try:
                results.append(run_one(owner_user_id=owner,account_id=account,
                            stream=stream,conn_factory=conn_factory,transport=transport))
            except MAIL.MailboxIdentityError:
                # An owner/grant can change between selection and run_one's
                # pre-lease checks. Do not starve the other commissioned
                # accounts. Do not advance this account's cursor or retry.
                # Shared SQLite/registry failures still escape the tick.
                results.append({"ok":False,"account_id":account,"stream":stream,
                                "status":"mailbox_identity_rejected"})
                break
    return results


def _loop():
    import release_drain as DRAIN
    interval=max(30,min(900,int(os.environ.get("CRM_MULTI_INBOUND_POLL_SECONDS","90"))))
    while not _stop.is_set() and enabled():
        try:
            DRAIN.run("crm",tick)
        except Exception:
            # Per-account failures remain isolated, and a later tick retries.
            pass
        _stop.wait(interval)


def start() -> bool:
    global _thread
    if not enabled() or (_thread and _thread.is_alive()):
        return False
    _stop.clear()
    _thread=threading.Thread(target=_loop,name="lanjing-personal-inbox",daemon=True)
    _thread.start()
    return True


def stop() -> None:
    _stop.set()
    if _thread and _thread.is_alive():
        _thread.join(timeout=10)


def status() -> dict:
    return {"enabled":enabled(),
            "thread_alive":bool(_thread and _thread.is_alive())}
