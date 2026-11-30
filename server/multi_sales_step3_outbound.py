"""4193 account-scoped SMTP control, reusing existing v2 queue and 4192 SMTP.

No second email business engine: approved CRM data is validated through
CONTROL / PROOF, MIME is frozen by the existing employee worker, and the
original 4192 transport sends the identical bytes from an isolated process.
The per-account v2 ledger claims BEFORE transport and never retries UNKNOWN.

Production physical sending requires a separately commissioned stop-proof for
the former writer, in addition to independent owner and release gates. This
file never provisions queues, activates 4192 cutover or sends on import.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import sqlite_connection_policy as SQLITE
import stat
import socket
from contextlib import closing
import tempfile
from pathlib import Path

from starlette.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_employee_transport_protocol as CONTROL
import multi_sales_employee_queue_v2 as QUEUE
import multi_sales_employee_smtp_worker as SMTP
import multi_sales_smtp_vault_m737 as VAULT
from multi_sales_mailbox_runtime_pool import RuntimeDenied,RuntimePreSMTPDenied

RELEASE='LANJING_4193_STEP3_SMTP_RELEASE_ENABLED'
CUTOVER='LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED'
SYNTHETIC='LANJING_4193_STEP3_SYNTHETIC_SMTP_ENABLED'
NO_STORE=HUB.NO_STORE
PROOF_DOMAIN=b'lanjing.step3.4193.writer-stop-proof.v1\x00'
MAX_BODY=CONTROL.MAX_BODY


class Stage3OutboundDenied(ValueError):
    pass
class Stage3PhysicalReleaseRevoked(RuntimePreSMTPDenied):
    """Authorization stopped before entering the original SMTP transport."""
    presend_reason='release_revoked'



def _temp_fixture(db:Path,queue:Path):
    temp=Path(tempfile.gettempdir()).resolve()
    return (os.environ.get('CRM_TEST_MODE')=='1'
            and os.environ.get(SYNTHETIC)=='1'
            and temp in Path(db).resolve().parents
            and temp in Path(queue).resolve().parents)


def _writer_stopped(root:Path, identity:CONTROL.Identity,*,key=None):
    """Stage5 installs a reviewable STOP ACK before any real sender release.

    Never infer from an unresponsive port or missing PID that the previous
    4192/4193 mail dispatcher cannot still submit a message.
    """
    file=Path(root)/'step3_writer_stop_proofs'/(
        HUB._slot(identity.mailbox_account_id,identity.sender)+'.json')
    if file.is_symlink() or file.parent.is_symlink():
        return False
    try:
        # Open once with NOFOLLOW, verify the same inode before parsing
        # signed data; never trust a path checked in a separate stat call.
        fd=os.open(file,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0))
        try:
            st=os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or
                st.st_uid!=os.getuid() or
                stat.S_IMODE(st.st_mode)&0o077 or
                not 16<=st.st_size<=2048):
                return False
            raw=os.read(fd,2049)
            if len(raw)!=st.st_size:return False
        finally:os.close(fd)
        info=json.loads(raw)
        if not isinstance(info,dict) or set(info)!={
                'version','account_id','owner_user_id','sender',
                'legacy_writer_stopped','phase','signature'}:
            return False
        sign=info.pop('signature')
        if (info!={'version':1,'account_id':identity.mailbox_account_id,
                   'owner_user_id':identity.owner_user_id,
                   'sender':identity.sender,'legacy_writer_stopped':True,
                   'phase':'exclusive_4193'}):
            return False
        master=VAULT.master_key(create=False) if key is None else key
        if not isinstance(master,bytes) or len(master)!=32:return False
        raw=json.dumps(info,sort_keys=True,separators=(',',':')).encode()
        expect=hmac.new(master,PROOF_DOMAIN+raw,hashlib.sha256).hexdigest()
        return isinstance(sign,str) and hmac.compare_digest(expect,sign)
    except (OSError,ValueError,TypeError,VAULT.VaultUnavailable):
        return False


def _eligible(db:Path,root:Path,identity:CONTROL.Identity,
              queue:Path,*,synthetic=False,cutover_key=None):
    # Never turn the synthetic fixture bypass into a production bypass:
    # temp-only + explicit TEST_MODE + a separate synthetic-only switch.
    if synthetic and _temp_fixture(db,queue):
        return True
    # STOP ACK is durable evidence of cutover, but it would be stale if an
    # old KeepAlive launchd writer were ever re-enabled. Recheck BOTH old
    # services before every production physical send. A failed launchctl
    # inspection is a deny, never an implicit authorization.
    from multi_sales_step5_writer_stop import old_services_remain_disabled
    return bool(os.environ.get('CRM_TEST_MODE')!='1'
        and os.environ.get(RELEASE)=='1'
        and os.environ.get(CUTOVER)=='1'
        and old_services_remain_disabled()
        and not _old_4192_listener_active()
        and _writer_stopped(root,identity,key=cutover_key))


def _old_4192_listener_active() -> bool:
    """Defense in depth: a legacy Alex listener vetoes new real SMTP.

    The required signed STOP proof is still decisive: merely closing the
    port does not prove the previous sender or its scheduler is retired.
    """
    try:
        with socket.create_connection(('127.0.0.1',4192),timeout=0.35):
            return True
    except ConnectionRefusedError:
        return False
    except OSError:
        # A timeout/other network ambiguity does NOT count as proof of stop.
        return True


def _identity(database:Path,root:Path,account,actor):
    registry=HUB.inspect_readonly(database,actor,account)
    spec=RUNTIME.spec_for(registry,root)
    identity=CONTROL.Identity(actor,account,spec.sender,
                              'http://127.0.0.1:4193').validate()
    return identity,spec.queue_path


def _root_key(*,test_key=None):
    if test_key is not None:
        if not isinstance(test_key,bytes) or len(test_key)<32:
            raise Stage3OutboundDenied('Transport root unavailable')
        return test_key
    try:return VAULT.master_key(create=False)
    except VAULT.VaultUnavailable:
        raise Stage3OutboundDenied('Transport root unavailable') from None


def _send_via_original(pool,identity,email_id,*,synthetic,ready):
    def original(message):
        if not ready():
            raise Stage3PhysicalReleaseRevoked('Physical sender release revoked')
        return pool.submit_original_mime(
            identity.owner_user_id,identity.mailbox_account_id,
            email_id=email_id,message=message,identity=identity,
            synthetic=synthetic,enabled=True)
    return original


def _send_result(db,queue,identity,pool,email_id,*,synthetic,ready,now=None):
    return SMTP.deliver_one(
        db,queue,identity,
        _send_via_original(pool,identity,email_id,
                           synthetic=synthetic,ready=ready),
        now=now,email_id=email_id,release_check=ready)


def dispatch_due(db:Path,root:Path,pool,actor,account,*,
                 now=None,synthetic=False,cutover_key=None):
    """Bounded scheduler one-shot; no 4193 service is auto-started by import.

    Run only in owner-bound, explicitly commissioned service lifecycle.
    Claims at most one already-approved due message. Unknown => HOLD.
    """
    # A changed timezone/physical-send policy requires a 4193 reload.
    # Deny BEFORE a one-use scheduled claim even if a caller bypasses the
    # normal unified scheduler.
    from multi_sales_step5_scheduler import runtime_policy_current
    if not runtime_policy_current():
        raise Stage3OutboundDenied('4193 local-time policy changed; reload mail hub')
    identity,queue=_identity(db,root,account,actor)
    QUEUE.inspect(identity,queue)
    def ready():
        return (_eligible(db,root,identity,queue,synthetic=synthetic,
                          cutover_key=cutover_key)
                and SMTP._owner_active(db,identity))
    if not ready():
        raise Stage3OutboundDenied('Current owner or physical cutover unavailable')
    if not QUEUE.has_due(identity,queue,now=now):
        return {'ok':True,'status':'no_due_job','smtp_called':False}
    if not synthetic and not pool.smtp_ready(actor,account,enabled=True):
        # Leave the durable job untouched. A circuit is an account outage,
        # not a failure of the next individual approved email.
        return {'ok':False,'status':'smtp_channel_wait','smtp_called':False,
                'circuit_open':pool.smtp_circuit_open(account)}
    return SMTP.deliver_one(db,queue,identity,
        # Scheduled due job ID is not known until after claim. The sender
        # must use the immutable Message-ID to resolve its one-use job.
        lambda message: _send_via_original(
            pool,identity,_email_id_for_mid(identity,queue,message),
            synthetic=synthetic,ready=ready)(message),
        now=now,release_check=ready)


def _email_id_for_mid(identity,queue,message):
    mid=str(message.get('Message-ID') or '')
    with closing(SQLITE.read_only(Path(queue), timeout=5)) as con:
        con.execute('PRAGMA query_only=ON')
        rows=con.execute('''SELECT external_id FROM outbox
            WHERE mailbox_account_id=? AND owner_user_id=? AND sender=?
            AND smtp_message_id=? AND status='sending' LIMIT 2''',
            (identity.mailbox_account_id,identity.owner_user_id,
             identity.sender,mid)).fetchall()
    if len(rows)!=1:raise Stage3OutboundDenied('No unique claimed SMTP Message-ID')
    return rows[0][0]


async def handle(request,*,database:Path,root:Path,pool,test_key=None,
                 synthetic=False,cutover_key=None):
    if request.client and request.client.host not in ('127.0.0.1','::1','testclient'):
        return JSONResponse({'ok':False,'status':'loopback_only'},
                            status_code=403,headers=NO_STORE)
    if request.method!='GET' and request.headers.get('content-length'):
        try:
            if int(request.headers['content-length'])>MAX_BODY:
                return JSONResponse({'ok':False,'status':'too_large'},
                                    status_code=413,headers=NO_STORE)
        except (ValueError,TypeError):
            return JSONResponse({'ok':False,'status':'invalid_request'},
                                status_code=400,headers=NO_STORE)
    raw=await request.body() if request.method=='POST' else b''
    if len(raw)>MAX_BODY:
        return JSONResponse({'ok':False,'status':'too_large'},
                            status_code=413,headers=NO_STORE)
    actor=request.headers.get(CONTROL.HEADERS[0], '')
    account=request.path_params.get('account_id','')
    try:
        identity,queue=_identity(database,root,account,actor)
        key=_root_key(test_key=test_key)
        verified=CONTROL.verify(identity,request.method,
            request.url.path,{k.lower():v for k,v in request.headers.items()},
            raw,key)
        # Signed identity is insufficient: read the current CRM approval,
        # owner, stop-development, MIME hash, intent and account transport.
        CONTROL.authorize_live(database,identity,verified)
    except (CONTROL.ControlAuthError,HUB.MailHubRegistryError,
            RUNTIME.RuntimeIsolationError,Stage3OutboundDenied,
            sqlite3.Error,ValueError,OSError):
        return JSONResponse({'ok':False,'status':'unauthorized'},
                            status_code=401,headers=NO_STORE)
    try:
        QUEUE.inspect(identity,queue)
    except (QUEUE.QueueRefused,OSError,sqlite3.Error):
        return JSONResponse({'ok':False,'status':'queue_not_commissioned'},
                            status_code=423,headers=NO_STORE)
    op=verified['operation'];eid=verified['email_id']
    if op=='receipt':
        result=await run_in_threadpool(QUEUE.receipt,identity,queue,eid)
        return JSONResponse(result,
            status_code=200 if result['ok'] else 404,headers=NO_STORE)
    if op=='cancel':
        try:
            result=await run_in_threadpool(
                QUEUE.cancel,identity,queue,verified)
            return JSONResponse(result,headers=NO_STORE)
        except (QUEUE.QueueRefused,OSError,sqlite3.Error):
            return JSONResponse({'ok':False,'status':'needs_reconcile',
                                 'safe_to_auto_retry':False},
                                status_code=409,headers=NO_STORE)
    def ready():
        return (_eligible(database,root,identity,queue,
                          synthetic=synthetic,cutover_key=cutover_key)
                and SMTP._owner_active(database,identity))
    from multi_sales_step5_scheduler import runtime_policy_current
    if not runtime_policy_current():
        return JSONResponse({'ok':False,'status':'policy_reload_required',
                             'safe_to_auto_retry':False},
                            status_code=503,headers=NO_STORE)
    if not ready():
        return JSONResponse({'ok':False,'status':'sending_not_commissioned'},
                            status_code=423,headers=NO_STORE)
    try:
        result=await run_in_threadpool(QUEUE.enqueue,identity,queue,verified)
        if op=='immediate' and not result.get('durable_replay'):
            outcome=await run_in_threadpool(
                _send_result,database,queue,identity,pool,eid,
                synthetic=synthetic,ready=ready)
            if not synthetic:
                import smtp_channel_alert_service as ALERT
                await run_in_threadpool(ALERT.observe,database,root,actor,account,outcome)
            result=await run_in_threadpool(QUEUE.receipt,identity,queue,eid)
        return JSONResponse(result,headers=NO_STORE)
    except (QUEUE.QueueRefused,SMTP.SMTPWorkerRefused,RuntimeDenied,
            Stage3OutboundDenied,sqlite3.Error,OSError):
        return JSONResponse({'ok':False,'status':'needs_reconcile',
                             'safe_to_auto_retry':False},
                            status_code=409,headers=NO_STORE)
