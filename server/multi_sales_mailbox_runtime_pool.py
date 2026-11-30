"""Persistent, isolated stage-2 mail contexts using the ORIGINAL 4192 engine.

Only non-network identity/approval probes and heartbeat are permitted. No IMAP,
SMTP, real queue initialization or CRM writes. Activation must be explicitly
commissioned after an authenticated current-owner check.
"""
from __future__ import annotations
import atexit
import hashlib
import json
import multiprocessing
import os
import sqlite3
import sqlite_connection_policy as SQLITE
from datetime import datetime,timezone
from contextlib import closing
from pathlib import Path
from threading import RLock

import multi_sales_smtp_settings_m736 as SETTINGS
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mailbox_server_vault as VAULT
import multi_sales_step3_imap_keys as SCAN_KEYS
import multi_sales_imap_attestation_m710 as IMAP_ATTEST
from multi_sales_mailbox_engine_registry import MailboxContext
from multi_sales_legacy_engine_worker import _child

class RuntimeDenied(ValueError): pass
class RuntimePreSMTPDenied(RuntimeDenied):
    """Child explicitly proved SMTP was never invoked; no mail sent."""
    confirmed_before_smtp=True
    presend_reason='smtp_connect'


def _record_smtp_delivery_diagnostic(queue_path,email_id,result,mime_bytes):
    """Private, bounded audit of a failed 4193 physical SMTP attempt.

    Do not persist MIME, recipient data, passwords or server error text.
    Diagnostics never authorize retry or affect the durable queue result.
    """
    if not isinstance(result,dict):result={}
    safe_status=frozenset((
        'smtp_result_ambiguous','smtp_presend_refused',
        'partial_recipient_acceptance','worker_operation_unavailable',
        'parent_transport_unknown','invalid_child_result'))
    safe_class=frozenset((
        'smtp_response','authentication','tls','dns','timeout','transport',
        'pre_smtp_other','circuit_open','unknown'))
    safe_exceptions=frozenset((
        'SMTPDataError','SMTPRecipientsRefused','SMTPAuthenticationError',
        'SMTPConnectError','SMTPServerDisconnected','SMTPResponseException',
        'SMTPException','TimeoutError','ConnectionResetError',
        'ConnectionRefusedError','BrokenPipeError','SSLError','gaierror',
        'OSError','unknown'))
    status=str(result.get('status') or 'invalid_child_result')
    cls=str(result.get('failure_class') or 'unknown')
    exc=str(result.get('exception_class') or result.get('error_type') or 'unknown')
    code=result.get('smtp_response_code')
    safe_stages=frozenset((
        'transaction_start','mail_from_command','mail_from_reply',
        'rcpt_to_command','rcpt_to_reply','data_command',
        'data_ready_354','data_command_refused','data_upload_started',
        'waiting_final_reply','smtp_accepted_250',
        'smtp_final_reply_refused','sendmail_returned',
        'stage_unavailable'))
    steps=[]
    for entry in (result.get('smtp_stage_trace') or [])[:28] if isinstance(
            result.get('smtp_stage_trace'),list) else []:
        if not isinstance(entry,dict) or entry.get('stage') not in safe_stages:
            continue
        ms=entry.get('elapsed_ms')
        if type(ms) is not int or not 0<=ms<=3600000:
            continue
        clean={'stage':entry['stage'],'elapsed_ms':ms}
        reply=entry.get('reply_code')
        if type(reply) is int and 100<=reply<=599:
            clean['reply_code']=reply
        steps.append(clean)
    elapsed=result.get('smtp_elapsed_ms')
    last=result.get('smtp_last_reply_code')
    record={
        'time_utc':datetime.now(timezone.utc).isoformat(),
        'email_id':email_id,
        'status':status if status in safe_status else 'invalid_child_result',
        'phase':('after_smtp_boundary'
                 if result.get('delivery_phase')=='after_smtp_boundary'
                 else 'before_smtp_proven'
                 if result.get('smtp_not_invoked') is True
                 else 'transport_unconfirmed'),
        'failure_class':cls if cls in safe_class else 'unknown',
        'exception_class':exc if exc in safe_exceptions else 'unknown',
        'smtp_response_code':code if type(code) is int and 100<=code<=599
                             else None,
        'smtp_stage':(result.get('smtp_stage') if
                      result.get('smtp_stage') in safe_stages
                      else 'stage_unavailable'),
        'smtp_stage_trace':steps,
        'smtp_elapsed_ms':elapsed if type(elapsed) is int and 0<=elapsed<=3600000 else None,
        'smtp_last_reply_code':last if type(last) is int and 100<=last<=599 else None,
        'mime_bytes':mime_bytes if type(mime_bytes) is int and mime_bytes>=0
                     else None,
        'safe_to_auto_retry':False,
    }
    try:
        dest=queue_path.parent/'smtp_delivery_diagnostics.jsonl'
        fd=os.open(dest,os.O_WRONLY|os.O_CREAT|os.O_APPEND|
                   getattr(os,'O_NOFOLLOW',0),0o600)
        with os.fdopen(fd,'a',encoding='utf-8') as audit:
            audit.write(json.dumps(record,ensure_ascii=True)+'\n')
    except (OSError,ValueError,TypeError):
        pass


class _Running:
    def __init__(self,ctx,revision,proc,pipe):
        self.ctx,self.revision,self.proc,self.pipe=ctx,revision,proc,pipe
    def close(self):
        try:
            if self.proc.is_alive(): self.pipe.send('stop')
        except (BrokenPipeError,EOFError,OSError): pass
        self.pipe.close()
        self.proc.join(2)
        if self.proc.is_alive():
            self.proc.terminate();self.proc.join(2)
        if self.proc.is_alive():
            self.proc.kill();self.proc.join(2)

class RuntimePool:
    """One immutable original-engine subprocess per authenticated account."""
    def __init__(self,database:Path,runtime_root:Path,legacy_root:Path,
                 *,resolver=None,loader=None,profile=None):
        self.db=Path(database);self.runtime=Path(runtime_root)
        self.legacy=Path(legacy_root)
        self.resolve=resolver or SETTINGS.resolve_owner_spec
        self.load=loader or VAULT.load_for_worker
        self.profile=profile or SETTINGS._load
        self._lock=RLock();self._running={};self._smtp_circuit={}
        atexit.register(self.close_all)

    def _owner(self,actor,account):
        spec=self.resolve(self.db,self.runtime,actor,account)
        if spec.owner_user_id!=actor or spec.account_id!=account:
            raise RuntimeDenied('Owner identity mismatch')
        # Saving an account's Vault profile is allowed before verification,
        # but booting any mailbox worker requires the formal verified state.
        with closing(SQLITE.read_only(self.db, timeout=5)) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute('PRAGMA query_only=ON')
            row=HUB._mailbox(conn,actor,account)
            if (row['verification_status']!='verified' or
                row['transport_status']!='ready' or
                row['email']!=spec.sender):
                raise RuntimeDenied('Mailbox not verified for runtime')
        ctx=MailboxContext(spec.account_id,spec.owner_user_id,spec.sender,
            spec.queue_path,'crm-vault:'+spec.slot)
        record=self.profile(self.runtime,spec)
        if record is None:raise RuntimeDenied('Owner Vault profile absent')
        return spec,ctx,SETTINGS._revision(record),record

    def _retire(self,account):
        old=self._running.pop(account,None)
        if old:old.close()

    def _spawn(self,ctx,revision,secret,profile,timeout=15):
        mp=multiprocessing.get_context('spawn')
        parent,child=mp.Pipe(duplex=True)
        proc=mp.Process(target=_child,args=(child,ctx,self.legacy))
        proc.start();child.close()
        try:
            seed=(SCAN_KEYS.derive_seed(ctx.account_id,ctx.owner_user_id,ctx.sender)
                  if IMAP_ATTEST.MAILBOX_PATTERN.fullmatch(ctx.sender) else None)
            # The worker receives only the server name/port and immutable
            # identity. Do not copy the Vault ciphertext/nonce across IPC.
            public_profile={k:profile[k] for k in (
                'account_id','owner_user_id','mailbox','smtp_host',
                'smtp_port','security','smtp_login')}
            parent.send({'action':'bootstrap','secret':secret,'persistent':True,
                         'smtp_profile':public_profile,'signing_seed':seed,
                         'crm_db':str(self.db.resolve())})
            if not parent.poll(timeout):raise RuntimeDenied('Worker bootstrap timed out')
            ready=parent.recv()
            if (ready.get('ok') is not True or
                ready.get('owner_user_id')!=ctx.owner_user_id or
                ready.get('account_id')!=ctx.account_id or
                ready.get('sender')!=ctx.sender or
                ready.get('queue')!=str(ctx.queue_path.resolve()) or
                ready.get('send_blocked') is not True or
                ready.get('schedule_blocked') is not True):
                raise RuntimeDenied('Original engine identity/approval check failed')
            return _Running(ctx,revision,proc,parent)
        except BaseException:
            parent.close();proc.join(1)
            if proc.is_alive():proc.terminate();proc.join(2)
            if proc.is_alive():proc.kill();proc.join(2)
            raise

    def activate(self,actor,account,*,enabled=False):
        if enabled is not True:raise RuntimeDenied('Account runtime disabled')
        with self._lock:
            try:
                spec,ctx,revision,profile=self._owner(actor,account)
                # Fresh Vault decryption per request makes revocation/key loss
                # fail closed. Plaintext never lives in pool state or output.
                secret=self.load(self.db,self.runtime,actor,account,spec,enabled=True)
                old=self._running.get(account)
                if old and (old.ctx!=ctx or old.revision!=revision or
                            not old.proc.is_alive()):
                    self._retire(account);old=None
                if old is None:
                    old=self._spawn(ctx,revision,secret,profile)
                    self._running[account]=old
                old.pipe.send('ping')
                if not old.pipe.poll(5):raise RuntimeDenied('Worker heartbeat timed out')
                pong=old.pipe.recv()
                if (pong.get('ok') is not True or pong.get('account_id')!=account
                    or pong.get('sender')!=ctx.sender
                    or pong.get('queue')!=str(ctx.queue_path.resolve())):
                    raise RuntimeDenied('Worker identity drift')
                return {'ok':True,'account_id':account,'owner_user_id':actor,
                        'sender':ctx.sender,'running':True,
                        'credentials':'crm_encrypted_vault',
                        'original_engine':True,'send_enabled':False,
                        'imap_enabled':False,'scheduler_enabled':False}
            except (SETTINGS.SMTPSettingsRefused,HUB.MailHubRegistryError,
                    sqlite3.Error,VAULT.ServerCredentialDenied,
                    RuntimeDenied,ValueError,OSError,EOFError,BrokenPipeError,
                    RuntimeError):
                # A foreign actor cannot shut down another employee's
                # legitimate worker just by naming its account ID.
                previous=self._running.get(account)
                if previous and previous.ctx.owner_user_id==actor:
                    self._retire(account)
                raise RuntimeDenied('Owner account runtime unavailable') from None

    def scan_inbox(self,actor,account,*,stream,after_uid,limit=25,
                   synthetic=False,enabled=False,receipt_nonce=None):
        """4193 -> original per-account IMAP engine via private OS pipe.

        No account-supplied host, credentials, folders, port or arbitrary
        original-engine function names are accepted.
        """
        if enabled is not True:raise RuntimeDenied('Mailbox IMAP not commissioned')
        with self._lock:
            self.activate(actor,account,enabled=True)
            worker=self._running.get(account)
            if not worker or worker.ctx.owner_user_id!=actor:
                raise RuntimeDenied('Mail worker owner unavailable')
            try:
                worker.pipe.send({
                    'action':'imap_scan','account_id':account,
                    'owner_user_id':actor,'sender':worker.ctx.sender,
                    'stream':stream,'folder':'INBOX','after_uid':after_uid,
                    'limit':limit,'synthetic':synthetic,
                    'receipt_nonce':receipt_nonce})
                if not worker.pipe.poll(65):
                    raise RuntimeDenied('IMAP scan timeout; cursor unchanged')
                result=worker.pipe.recv()
                if (not isinstance(result,dict) or result.get('ok') is not True
                    or result.get('account_id')!=account
                    or result.get('owner_user_id')!=actor
                    or result.get('mailbox_id')!=worker.ctx.sender
                    or result.get('stream')!=stream):
                    raise RuntimeDenied('Original IMAP worker rejected scan')
                return result
            except (OSError,EOFError,BrokenPipeError,RuntimeDenied,ValueError):
                self._retire(account)
                raise RuntimeDenied('Account IMAP scan unavailable') from None

    def inspect_imap(self,actor,account,*,operation,params=None,enabled=False,
                     synthetic=False):
        """Scoped original engine bootstrap, thread lookup, header search."""
        if (enabled is not True or operation not in
            ('imap_bootstrap','imap_thread','imap_history')):
            raise RuntimeDenied('IMAP operation not commissioned')
        with self._lock:
            self.activate(actor,account,enabled=True)
            worker=self._running.get(account)
            if not worker or worker.ctx.owner_user_id!=actor:
                raise RuntimeDenied('IMAP worker owner mismatch')
            command={'action':operation,'account_id':account,
                     'owner_user_id':actor,'sender':worker.ctx.sender,
                     'synthetic':synthetic,**dict(params or {})}
            try:
                worker.pipe.send(command)
                if not worker.pipe.poll(65):
                    raise RuntimeDenied('Original IMAP metadata timed out')
                value=worker.pipe.recv()
                if (not isinstance(value,dict) or
                    value.get('account_id')!=account or
                    value.get('owner_user_id')!=actor or
                    value.get('mailbox_id')!=worker.ctx.sender or
                    value.get('operation')!=operation):
                    raise RuntimeDenied('Original IMAP operation failed')
                return value
            except (OSError,EOFError,BrokenPipeError,RuntimeDenied,ValueError):
                self._retire(account)
                raise RuntimeDenied('Original IMAP metadata unavailable') from None

    def smtp_ready(self,actor,account,*,enabled=False):
        """Probe the exact existing employee SMTP process before a queue claim."""
        if enabled is not True:raise RuntimeDenied('SMTP readiness not commissioned')
        with self._lock:
            self.activate(actor,account,enabled=True)
            worker=self._running.get(account)
            if not worker or worker.ctx.owner_user_id!=actor:
                raise RuntimeDenied('SMTP readiness owner mismatch')
            try:
                worker.pipe.send({'action':'smtp_readiness','account_id':account,
                                  'owner_user_id':actor,'sender':worker.ctx.sender})
                if not worker.pipe.poll(50):
                    raise RuntimeDenied('SMTP readiness timeout')
                reply=worker.pipe.recv()
                if (not isinstance(reply,dict) or reply.get('ok') is not True
                    or reply.get('account_id')!=account
                    or reply.get('owner_user_id')!=actor
                    or reply.get('sender')!=worker.ctx.sender
                    or reply.get('smtp_messages_sent')!=0):
                    raise RuntimeDenied('SMTP readiness receipt mismatch')
                self._smtp_circuit[account]=reply.get('circuit_open') is True
                return reply.get('ready') is True
            except (OSError,EOFError,BrokenPipeError,RuntimeDenied,ValueError):
                self._smtp_circuit[account]=False
                self._retire(account)
                return False

    def smtp_circuit_open(self,account):
        with self._lock:return bool(self._smtp_circuit.get(account))

    def submit_original_mime(self,actor,account,*,email_id,message,
                             identity,enabled=False,synthetic=False):
        """One claim -> original 4192 SMTP/Sent engine, never a new mailer.

        The preexisting employee SMTP queue owns one-use delivery status;
        M643 frozen physical MIME gate and formal CRM approval are rechecked
        here immediately before handing exact bytes to the original engine.
        A timeout is UNCONDITIONALLY unknown; never retry automatically.
        """
        if enabled is not True:
            raise RuntimeDenied('Step3 SMTP not commissioned')
        import multi_sales_employee_queue_v2 as QUEUE
        import multi_sales_employee_transport_protocol as CONTROL
        import multi_sales_iris_dispatch_proof as PROOF
        from email import policy
        with self._lock:
            spec,ctx,revision,profile=self._owner(actor,account)
            if (not isinstance(identity,CONTROL.Identity) or
                identity.owner_user_id!=actor or
                identity.mailbox_account_id!=account or
                identity.sender!=ctx.sender or
                identity.endpoint!='http://127.0.0.1:4193'):
                raise RuntimeDenied('SMTP physical identity mismatch')
            with closing(SQLITE.read_only(self.db, timeout=5)) as con:
                con.row_factory=sqlite3.Row
                con.execute('PRAGMA query_only=ON')
                formal=HUB._mailbox(con,actor,account)
                if (formal['transport_key']!='http://127.0.0.1:4193'
                    or formal['enabled']!=1):
                    raise RuntimeDenied('SMTP owner cutover not complete')
            QUEUE.inspect(identity,ctx.queue_path)
            receipt=QUEUE.receipt(identity,ctx.queue_path,email_id)
            if (receipt.get('status')!='sending' or
                str(receipt.get('smtp_message_id') or '')!=
                str(message.get('Message-ID') or '')):
                raise RuntimeDenied('No one-use SMTP delivery claim')
            PROOF.verify_physical_send(self.db,ctx.queue_path,message,
                                       employee_identity=identity)
            raw=message.as_bytes(policy=policy.SMTP)
            if not 0<len(raw)<=20*1024*1024:
                raise RuntimeDenied('Frozen SMTP MIME size invalid')
            # Durable exact SMTP bytes before crossing the private transport boundary.
            # Fail closed before SMTP if the private spool cannot be written.
            if not synthetic:
                from email_sent_archive_recovery import persist_mime
                try:
                    persist_mime(ctx.queue_path,email_id,raw)
                except (OSError,ValueError) as exc:
                    raise RuntimePreSMTPDenied('Cannot persist frozen SMTP MIME') from exc
            # Fresh per-account owner+Vault check, worker never receives
            # arbitrary credentials or a second sender's runtime.
            try:
                self.activate(actor,account,enabled=True)
            except RuntimeDenied as exc:
                # Bootstrap fails before the private SMTP command is sent.
                raise RuntimePreSMTPDenied('Original SMTP child not ready') from exc
            worker=self._running[account]
            result=None
            try:
                worker.pipe.send({
                    'action':'smtp_delivery','account_id':account,
                    'owner_user_id':actor,'sender':ctx.sender,'email_id':email_id,
                    'message_id':str(message.get('Message-ID') or ''),
                    'mime':raw,'mime_sha256':hashlib.sha256(raw).hexdigest(),
                    'synthetic':synthetic})
                if not worker.pipe.poll(120):
                    raise RuntimeDenied('SMTP outcome unknown after timeout')
                result=worker.pipe.recv()
                if (not isinstance(result,dict) or
                    result.get('accepted') is not True or
                    result.get('ok') is not True):
                    _record_smtp_delivery_diagnostic(
                        worker.ctx.queue_path,email_id,result,len(raw))
                if (isinstance(result,dict) and
                    result.get('status')=='smtp_presend_refused' and
                    result.get('smtp_not_invoked') is True and
                    result.get('reason_code') in ('smtp_connection','physical_preflight') and
                    result.get('accepted') is False and
                    result.get('smtp_messages_sent')==0):
                    # Durable, sanitized evidence for the next incident.
                    # Launchd sends stdout/stderr to /dev/null, so ordinary
                    # logging previously lost the only failure classification.
                    try:
                        cls=str(result.get('failure_class') or
                                result.get('error_type') or 'unknown')
                        if cls not in ('authentication','tls','dns','timeout',
                                       'transport','pre_smtp_other','circuit_open',
                                       'ApprovalProofError','LegacyContextError'):
                            cls='unknown'
                        record={'time_utc':datetime.now(timezone.utc).isoformat(),
                                'email_id':email_id,'class':cls,
                                'phase':str(result.get('reason_code'))}
                        # These are fixed human-readable approval gate names,
                        # never SMTP/provider exceptions or raw MIME content.
                        safe_detail=str(result.get('failure_detail') or '')
                        if cls=='ApprovalProofError' and safe_detail in (
                            'Current source draft lacks unrevoked personal approval',
                            'No unique personal durable job in sending state',
                            'SMTP content is not the exact human-approved hash',
                            'SMTP MIME plaintext differs from approved queue',
                            'Scheduled timestamp differs from human-approved version',
                            'Employee private queue not independently commissioned',
                            'No dedicated employee SMTP transport',
                            'CRM account/owner/signature source check failed',
                            'Employee sender is not the authenticated owner',
                            'SMTP MIME headers differ from stored personal job',
                            'Private durable outbox unavailable',
                            'Formal CRM approval record unavailable'):
                            record['approval_gate']=safe_detail
                        path=worker.ctx.queue_path.parent/'smtp_preflight_diagnostics.jsonl'
                        flags=os.O_WRONLY|os.O_CREAT|os.O_APPEND|getattr(os,'O_NOFOLLOW',0)
                        fd=os.open(path,flags,0o600)
                        with os.fdopen(fd,'a',encoding='utf-8') as log:
                            log.write(json.dumps(record,ensure_ascii=True)+'\n')
                    except (OSError,ValueError,TypeError):
                        pass
                    raise RuntimePreSMTPDenied(
                        'Original SMTP child confirmed connect/login failure before DATA')
                if (not isinstance(result,dict) or
                    result.get('accepted') is not True or
                    result.get('ok') is not True):
                    raise RuntimeDenied('SMTP acceptance not proven')
                return {'accepted':True,
                        'archive_failed':bool(result.get('archive_failed')),
                        'archive_confirmed':not bool(result.get('synthetic')) and
                            not bool(result.get('archive_failed')),
                        'synthetic':bool(result.get('synthetic'))}
            except RuntimePreSMTPDenied:
                self._retire(account)
                raise
            except (OSError,EOFError,BrokenPipeError,RuntimeDenied,ValueError):
                if result is None:
                    _record_smtp_delivery_diagnostic(
                        worker.ctx.queue_path,email_id,
                        {'status':'parent_transport_unknown'},len(raw))
                self._retire(account)
                raise RuntimeDenied('SMTP outcome requires manual reconciliation') from None

    def close_owner(self,actor,account):
        with self._lock:
            try:self._owner(actor,account)
            except (SETTINGS.SMTPSettingsRefused,HUB.MailHubRegistryError,
                    sqlite3.Error,ValueError,OSError):
                raise RuntimeDenied('Mailbox owner not authorized') from None
            old=self._running.get(account)
            if old and old.ctx.owner_user_id!=actor:
                raise RuntimeDenied('Mailbox owner mismatch')
            self._retire(account)

    def close_all(self):
        with self._lock:
            for account in list(self._running):self._retire(account)
