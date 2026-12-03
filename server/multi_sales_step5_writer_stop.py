"""Create a signed former-writer STOP ACK after actual host service stop.

The STOP proof is necessary, NOT sufficient, for physical SMTP: the actual
4193 dispatcher independently checks its current CRM approval, queue state,
port 4192, owner and separate release switches every time. No services are
stopped or SMTP messages sent by this module.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import socket
import stat
import subprocess
import sqlite3
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB
import multi_sales_employee_transport_protocol as CONTROL
import multi_sales_step3_outbound as OUT
import multi_sales_smtp_vault_m737 as VAULT

SERVICES=('com.lanjing.email-readonly',
          'com.lanjing.crm.iris.emailmcp')


class StopProofDenied(ValueError):
    pass


def _absent_port(port:int):
    try:
        with socket.create_connection(('127.0.0.1',port),timeout=0.4):
            return False
    except ConnectionRefusedError:
        return True
    except OSError:
        return False  # timeout/unknown is not a STOP acknowledgement


def _launchd_disabled(label:str):
    """Both unloaded AND administratively disabled; KeepAlive can't revive."""
    if label not in SERVICES:return False
    try:
        path=f'gui/{os.getuid()}/{label}'
        active=subprocess.run(['/bin/launchctl','print',path],
            capture_output=True,timeout=4,check=False)
        if active.returncode==0:return False
        disabled=subprocess.run(['/bin/launchctl','print-disabled',
              f'gui/{os.getuid()}'],capture_output=True,
              text=True,timeout=4,check=False)
        if disabled.returncode!=0:return False
        # launchctl print-disabled contains entries like:
        #   "com.company.service" => disabled
        import re
        return bool(re.search(r'"'+re.escape(label)+
            r'"\s*=>\s*disabled\b',disabled.stdout))
    except (OSError,subprocess.SubprocessError):
        return False


def host_stop_verified():
    return (old_services_remain_disabled()
            and _absent_port(4192) and _absent_port(4193))


def old_services_remain_disabled():
    """Persistent single-writer fence: checked again for every physical send."""
    return all(_launchd_disabled(x) for x in SERVICES)


def _legacy_drained(runtime_root:Path,*,allow_active_leases:bool=False,
                    post_cutover_approved_since:str|None=None):
    """No old queued SMTP may be silently abandoned during a STOP cutover."""
    base=Path(runtime_root).resolve().parent
    paths=(base.parent/'luoke-email-mcp/lanjing_outbox.db',
           base/'runtime/iris_email_outbox.db')
    try:
        for file in paths:
            if file.is_symlink() or not file.is_file():return False
            with closing(sqlite3.connect(file.resolve().as_uri()+'?mode=ro',
                                         uri=True,timeout=5)) as conn:
                conn.execute('PRAGMA query_only=ON')
                if conn.execute("SELECT count(*) FROM outbox WHERE status IN "
                    "('pending','scheduled','sending','delivery_unknown')").fetchone()[0]:
                    return False
        import database_access as DB_ACCESS
        import time as _time
        crm=base/'server/data/lanjing_crm.db'
        with closing(DB_ACCESS.open_readonly(crm.resolve(),timeout=5)) as conn:
            conn.execute('PRAGMA query_only=ON')
            # Initial STOP proof issuance remains STRICT: no unbound approved
            # mail is allowed. After that signed cutover, an accidentally
            # created, unbound, unsent NEW approval is quarantined by the
            # retired legacy transport; it must not freeze already valid
            # 4193 employee jobs across every subsequent CRM restart.
            # Old/pre-cutover approvals and ANY unbound queued/sending record
            # still reject readiness. Such exception never enables sending.
            if post_cutover_approved_since is None:
                unbound=conn.execute("""SELECT count(*) FROM email_outbox
                   WHERE mailbox_account_id IS NULL
                     AND status IN ('approved','scheduled','sending')""").fetchone()[0]
            else:
                unbound=conn.execute("""SELECT count(*) FROM email_outbox
                   WHERE mailbox_account_id IS NULL
                     AND status IN ('approved','scheduled','sending')
                     AND NOT (status='approved' AND approval_status='approved'
                       AND created_at>=? AND approved_at IS NOT NULL
                       AND email_mcp_msgid IS NULL
                       AND smtp_message_id IS NULL AND sent_at IS NULL
                       AND scheduled_at IS NULL
                       AND transport_job_account_id IS NULL)""",
                       (post_cutover_approved_since,)).fetchone()[0]
            if unbound:
                return False
            if not allow_active_leases and conn.execute("""SELECT count(*) FROM email_account_sync_leases
                WHERE lease_token IS NOT NULL
                  AND lease_expires_at>?""",(int(_time.time()),)).fetchone()[0]:
                return False
            # Preserve STRICT pre-cutover STOP: historical 4192 unknown
            # deliveries with an outstanding approval must freeze cutover.
            # After 4193 cutover, a signed one-use personal queue can end in
            # delivery_unconfirmed WITHOUT revoking original approval.
            # Such a CRM row is already terminal and cannot authorize
            # physical SMTP again. Only the exact, audited, owner-bound 4193
            # terminal result may be exempted from this LEGACY drain check.
            unknown=conn.execute("""SELECT id FROM email_outbox
                WHERE status IN ('delivery_unconfirmed','sent_archive_failed')
                  AND approval_status!='revoked'""").fetchall()
            if unknown and post_cutover_approved_since is None:
                return False
            for (email_id,) in unknown:
                allowed=conn.execute("""SELECT 1 FROM email_outbox e
                  JOIN personal_email_handoff_intents h ON h.email_id=e.id
                  JOIN mailbox_transport_profiles p
                    ON p.mailbox_account_id=e.mailbox_account_id
                  WHERE e.id=? AND e.status='delivery_unconfirmed'
                    AND e.approval_status='approved'
                    AND e.mailbox_account_id IS NOT NULL
                    AND e.sales_owner_user_id IS NOT NULL
                    AND e.transport_job_account_id=e.mailbox_account_id
                    AND e.smtp_status='delivery_unknown'
                    AND e.delivery_status='delivery_unconfirmed'
                    AND e.smtp_message_id IS NULL AND e.sent_at IS NULL
                    AND e.crm_event_id IS NULL
                    AND e.email_mcp_msgid IS NOT NULL
                    AND e.scheduled_at>=?
                    AND e.approved_content_hash=e.content_hash
                    AND e.approved_content_hash IS NOT NULL
                    AND h.sales_owner_user_id=e.sales_owner_user_id
                    AND h.mailbox_account_id=e.mailbox_account_id
                    AND h.remote_msgid=e.email_mcp_msgid
                    AND h.approved_content_hash=e.approved_content_hash
                    AND h.send_at_beijing=e.send_at_beijing
                    AND h.state='delivery_unknown'
                    AND p.transport_key='http://127.0.0.1:4193'
                    AND p.status='ready'
                    AND EXISTS (SELECT 1 FROM change_log g
                       WHERE g.entity='email_outbox' AND g.entity_id=e.id
                         AND g.field='status'
                         AND g.actor='4193_signed_terminal_result_reconciler'
                         AND g.new_value='delivery_unconfirmed'
                         AND g.changed_at>=?)
                  LIMIT 1""",
                  (email_id,post_cutover_approved_since,post_cutover_approved_since)).fetchone()
                if not allowed:return False
        return True
    except (OSError,sqlite3.Error,DB_ACCESS.DBError):
        return False



def post_cutover_drained(runtime_root:Path,*,allow_active_leases:bool=True)->bool:
    """Post-switch startup/readiness may quarantine only NEW unsent approvals.

    Pre-switch approvals, all durable old jobs, SMTP attempts and unknown
    deliveries still veto startup. The first STOP proof issuance intentionally
    calls strict _legacy_drained without this post-switch exception.
    """
    marker=Path(runtime_root)/'step5_transition_hold.active'
    try:
        if marker.is_symlink() or not marker.is_file():
            return False
        if marker.read_bytes()!=b'lanjing-step5-legacy-scanners-held-v1\n':
            return False
        cutoff=datetime.fromtimestamp(marker.stat().st_mtime,
                 ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M:%S')
    except (OSError,ValueError,OverflowError):
        return False
    return _legacy_drained(runtime_root,allow_active_leases=allow_active_leases,
                           post_cutover_approved_since=cutoff)

def issue(runtime_root:Path,identity:CONTROL.Identity,*,
          backup_decision:str,operator_authorized:bool=False):
    if (backup_decision not in ('yes','no') or
            not operator_authorized):
        raise StopProofDenied('Owner backup decision and operator authorization required')
    identity.validate()
    if os.environ.get('CRM_TEST_MODE')=='1':
        raise StopProofDenied('Production STOP proof cannot be issued in test mode')
    if not host_stop_verified():
        raise StopProofDenied('Both old launchd writers must be unloaded, disabled and unbound')
    if not _legacy_drained(runtime_root):
        raise StopProofDenied('Old queues, approved schedules or inbox leases not drained')
    key=VAULT.master_key(create=False)
    if len(key)!=32:raise StopProofDenied('CRM Vault signing root invalid')
    info={'version':1,'account_id':identity.mailbox_account_id,
          'owner_user_id':identity.owner_user_id,
          'sender':identity.sender,'legacy_writer_stopped':True,
          'phase':'exclusive_4193'}
    raw=json.dumps(info,sort_keys=True,separators=(',',':')).encode()
    sig=hmac.new(key,OUT.PROOF_DOMAIN+raw,hashlib.sha256).hexdigest()
    root=Path(runtime_root).resolve()
    folder=root/'step3_writer_stop_proofs'
    if root.is_symlink() or folder.is_symlink():
        raise StopProofDenied('Unsafe writer-stop proof path')
    folder.mkdir(parents=True,exist_ok=True,mode=0o700)
    if stat.S_IMODE(folder.stat().st_mode)&0o077:
        raise StopProofDenied('Writer-stop proof folder not private')
    path=folder/(HUB._slot(identity.mailbox_account_id,identity.sender)+'.json')
    content=json.dumps({**info,'signature':sig},sort_keys=True,
                       separators=(',',':')).encode()
    fd=os.open(str(path),os.O_WRONLY|os.O_CREAT|os.O_EXCL|
               getattr(os,'O_NOFOLLOW',0),0o600)
    try:
        if os.write(fd,content)!=len(content):
            raise StopProofDenied('Incomplete STOP proof write')
        os.fsync(fd)
    finally:os.close(fd)
    if not OUT._writer_stopped(root,identity):
        raise StopProofDenied('STOP proof cannot be independently verified')
    return {'ok':True,'account_id':identity.mailbox_account_id,
            'old_services_stopped':True,'proof_verified':True,
            'smtp_sent':0,'crm_written':0}
