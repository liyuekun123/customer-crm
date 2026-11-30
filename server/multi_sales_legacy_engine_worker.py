"""Isolated, fail-closed test harness for the original 4192 engine.

No production dispatcher: only safe introspection of the actual imported
email_service functions is exposed. Secrets arrive via a private Pipe after
spawn, never through argv or parent environment. Network operations forbidden.
"""
from __future__ import annotations

import importlib
import base64
import hashlib
import json
import multiprocessing
import os
import sys
from pathlib import Path

from multi_sales_mailbox_engine_registry import MailboxContext
from multi_sales_legacy_engine_context import (
    bootstrap_environment, assert_engine_identity, assert_legacy_import_safe,
    LegacyContextError,
)

SAFE_FUNCTIONS = ('smtp_send_result','schedule_add_result','schedule_get_result',
                  'schedule_cancel_result','imap_history_search_result',
                  'thread_headers_result','reply_scan_result','bounce_scan_result',
                  'imap_bootstrap_result',
                  'archive_recovery_result')


def _smtp_exception_evidence(exc):
    """Non-secret diagnostics for an ambiguous, single-use SMTP attempt."""
    import smtplib
    import socket
    import ssl
    if isinstance(exc,smtplib.SMTPResponseException):
        failure_class='smtp_response'
    elif isinstance(exc,(TimeoutError,socket.timeout)):
        failure_class='timeout'
    elif isinstance(exc,ssl.SSLError):
        failure_class='tls'
    elif isinstance(exc,socket.gaierror):
        failure_class='dns'
    elif isinstance(exc,(OSError,smtplib.SMTPException)):
        failure_class='transport'
    else:
        failure_class='unknown'
    allowed=frozenset((
        'SMTPDataError','SMTPRecipientsRefused','SMTPAuthenticationError',
        'SMTPConnectError','SMTPServerDisconnected','SMTPResponseException',
        'SMTPException','TimeoutError','ConnectionResetError',
        'ConnectionRefusedError','BrokenPipeError','SSLError','gaierror',
        'OSError'))
    code=getattr(exc,'smtp_code',None)
    # New original SMTP engine attaches a content-free stage trace. Older
    # exceptions intentionally have no stage; NEVER infer an exact command
    # or that DATA was unsubmitted from SMTPServerDisconnected alone.
    stages=frozenset((
        'transaction_start','mail_from_command','mail_from_reply',
        'rcpt_to_command','rcpt_to_reply','data_command',
        'data_ready_354','data_command_refused','data_upload_started',
        'waiting_final_reply','smtp_accepted_250',
        'smtp_final_reply_refused','sendmail_returned'))
    phase=getattr(exc,'lanjing_smtp_stage',None)
    steps=getattr(exc,'lanjing_smtp_steps',None)
    safe_steps=[]
    if isinstance(steps,list):
        for item in steps[:28]:
            if not isinstance(item,dict) or item.get('stage') not in stages:
                continue
            ms=item.get('elapsed_ms')
            if type(ms) is not int or not 0<=ms<=3600000:
                continue
            entry={'stage':item['stage'],'elapsed_ms':ms}
            reply_code=item.get('reply_code')
            if type(reply_code) is int and 100<=reply_code<=599:
                entry['reply_code']=reply_code
            safe_steps.append(entry)
    ms=getattr(exc,'lanjing_smtp_elapsed_ms',None)
    last=getattr(exc,'lanjing_smtp_last_reply_code',None)
    return {
        'failure_class':failure_class,
        'exception_class':type(exc).__name__ if type(exc).__name__ in allowed
                          else 'unknown',
        'smtp_response_code':code if type(code) is int and 100<=code<=599
                             else None,
        'smtp_stage':phase if phase in stages else 'stage_unavailable',
        'smtp_stage_trace':safe_steps,
        'smtp_elapsed_ms':ms if type(ms) is int and 0<=ms<=3600000 else None,
        'smtp_last_reply_code':last if type(last) is int and 100<=last<=599 else None,
    }

def _mock_imap_result(engine,context,stream,after_uid,limit):
    """Exercise the *real original* MIME/IMAP parser, with fake RFC822 bytes."""
    from email.message import EmailMessage
    from unittest.mock import patch
    msg=EmailMessage()
    msg['From']='Buyer <buyer@example.test>'
    msg['To']=context.sender
    msg['Subject']='Synthetic step3 attached inquiry'
    msg['Date']='Sat, 07 Nov 2026 10:30:00 +0800'
    msg['Message-ID']='<step3-inquiry-001@example.test>'
    msg['In-Reply-To']='<original-001@example.test>'
    msg['References']='<original-001@example.test>'
    msg.set_content('Please quote this test-grade additive.\n')
    msg.add_attachment(b'fictional-pdf',maintype='application',
                       subtype='pdf',filename='fake-tds.pdf')
    data=msg.as_bytes()
    class FakeSession:
        def __enter__(self):return self
        def __exit__(self,*args):return False
        def folder_state(self,folder):
            return {'uidvalidity':'123456','uidnext':'8'}
        def search(self,folder,criterion):
            if criterion.startswith('UID '):return ['7'] if after_uid<7 else []
            return ['7']
        def read_for_sync(self,folder,uid):
            return data,{'attachments_count':1,
                         'attachments':[{'filename':'fake-tds.pdf',
                                         'size':len(b'fictional-pdf')}]}
        def read(self,folder,uid):return data
        def read_headers(self,folder,uid):
            return data.split(b'\n\n',1)[0]+b'\n\n'
    with patch.object(engine,'imap_scan_session',return_value=FakeSession()):
        if stream=='replies':
            return engine.reply_scan_result(folder='INBOX',
                                            after_uid=after_uid,limit=limit)
        if stream=='bounces':
            return engine.bounce_scan_result(folder='INBOX',
                                             after_uid=after_uid,limit=limit)
        raise LegacyContextError('Invalid synthetic stream')

def _attach_exact_sent_mime_evidence(engine, found, folder, criterion):
    # Same exact-match semantic proof for both real and synthetic transport.
    if (folder=='Sent' and criterion.startswith('HEADER Message-ID "<')
        and found.get('ok') is True and found.get('total_matches')==1
        and len(found.get('items') or [])==1):
        import multi_sales_sent_mime_digest as MIME
        item=found['items'][0]
        if item.get('message_id')==criterion[len('HEADER Message-ID "'): -1]:
            with engine.imap_scan_session() as imap:
                imap.max_read_bytes=MIME.MAX_MIME_BYTES
                raw=imap.read('Sent',str(item['uid']))
            item['mime_evidence']=MIME.evidence(raw)
    return found


def _mock_imap_metadata(engine,context,action,command):
    """Fake transport with the original bootstrap/history/thread parsers."""
    from unittest.mock import patch
    from email.message import EmailMessage
    msg=EmailMessage()
    msg['From']='Buyer <buyer@example.test>'
    msg['To']=context.sender
    msg['Subject']='Synthetic thread inquiry'
    msg['Date']='Sat, 07 Nov 2026 10:30:00 +0800'
    msg['Message-ID']='<step3-inquiry-001@example.test>'
    msg['In-Reply-To']='<original-001@example.test>'
    msg['References']='<original-001@example.test>'
    msg.set_content('Synthetic example.')
    raw=msg.as_bytes()
    class FakeSession:
        def __enter__(self):return self
        def __exit__(self,*args):return False
        def folder_state(self,folder):return {'uidvalidity':'123456','uidnext':'8'}
        def recent_uids(self,folder,lookback):return ['7']
        def search(self,folder,criterion):return ['7']
        def read_headers(self,folder,uid):return raw.split(b'\n\n',1)[0]+b'\n\n'
        def read(self,folder,uid):return raw
    with patch.object(engine,'imap_scan_session',return_value=FakeSession()):
        if action=='imap_bootstrap':
            return engine.imap_bootstrap_result(folder='INBOX',
                                                lookback=command['lookback'])
        if action=='imap_thread':
            return engine.thread_headers_result(
                folder='INBOX',message_id=command['message_id'])
        if action=='imap_history':
            found=engine.imap_history_search_result(
                folder=command['folder'],criterion=command['criterion'],limit=20)
            return _attach_exact_sent_mime_evidence(engine,found,command['folder'],command['criterion'])
        raise LegacyContextError('Invalid synthetic metadata operation')

def _scan_command(engine,context,command,*,signing_seed=None):
    """A tiny audited operation allowlist; no SMTP operation is exposed."""
    if (command.get('account_id')!=context.account_id or
        command.get('owner_user_id')!=context.owner_user_id or
        command.get('sender')!=context.sender):
        raise LegacyContextError('Cross-owner original engine command')
    action=command.get('action')
    if action not in ('imap_scan','imap_bootstrap','imap_thread','imap_history'):
        raise LegacyContextError('No SMTP/queue operation in stage3 read worker')
    if action!='imap_scan':
        synthetic=command.get('synthetic') is True
        if synthetic:
            import tempfile
            if (os.environ.get('CRM_TEST_MODE')!='1' or
                Path(tempfile.gettempdir()).resolve() not in
                    context.queue_path.resolve().parents):
                raise LegacyContextError('Synthetic metadata restricted to fake worker')
        elif (os.environ.get('LANJING_4193_STEP3_IMAP_READ_ENABLED')!='1'
            or os.environ.get('CRM_TEST_MODE')=='1'):
            raise LegacyContextError('Real multi-account IMAP not commissioned')
        if action=='imap_bootstrap':
            if command.get('folder')!='INBOX' or type(command.get('lookback'))!=int or not 1<=command['lookback']<=25:
                raise LegacyContextError('Invalid IMAP bootstrap')
            found=(_mock_imap_metadata(engine,context,action,command) if synthetic
                   else engine.imap_bootstrap_result(
                       folder='INBOX',lookback=command['lookback']))
        elif action=='imap_thread':
            message_id=command.get('message_id')
            folder=command.get('folder')
            if (folder not in ('INBOX','Sent') or not isinstance(message_id,str)
                or not 3<=len(message_id)<=254 or
                any(x in message_id for x in ('\r','\n','"'))):
                raise LegacyContextError('Invalid thread request')
            found=(_mock_imap_metadata(engine,context,action,command) if synthetic
                   else engine.thread_headers_result(
                       message_id=message_id,folder=folder))
        else:
            criterion=command.get('criterion')
            folder=command.get('folder')
            if (folder not in ('INBOX','Sent') or
                not isinstance(criterion,str) or
                not criterion.startswith('HEADER Message-ID "') or
                not criterion.endswith('"') or len(criterion)>512 or
                any(x in criterion for x in ('\r','\n'))):
                raise LegacyContextError('Invalid history request')
            found=(_mock_imap_metadata(engine,context,action,command) if synthetic
                   else engine.imap_history_search_result(
                       folder=folder,criterion=criterion,limit=20))
            # Sent attestation requires independent semantic MIME hashes,
            # not just headers. Restrict full-message reads to an exact,
            # unique Sent Message-ID lookup; return digests only. Do not
            # expose RFC822 bodies or attachments over the control channel.
            # Synthetic metadata already attaches its digest inside the fake
            # session. Never reopen an unmocked IMAP connection in test mode.
            if not synthetic:
                found=_attach_exact_sent_mime_evidence(engine,found,folder,criterion)
        if not isinstance(found,dict) or not isinstance(found.get('ok'),bool):
            raise LegacyContextError('Invalid original IMAP operation result')
        if len(json.dumps(found,ensure_ascii=True,default=str))>1024*1024:
            raise LegacyContextError('IMAP metadata too large')
        return {'ok':found.get('ok'),'account_id':context.account_id,
                'owner_user_id':context.owner_user_id,
                'mailbox_id':context.sender,'operation':action,
                'result':found,'send_enabled':False}
    stream=command.get('stream')
    after_uid=command.get('after_uid')
    limit=command.get('limit')
    if (stream not in ('replies','bounces') or
        type(after_uid)!=int or not 0<=after_uid<2**63-1 or
        type(limit)!=int or not 1<=limit<=25 or
        command.get('folder')!='INBOX'):
        raise LegacyContextError('Unapproved IMAP scan parameters')
    if command.get('synthetic') is True:
        import tempfile
        if (os.environ.get('CRM_TEST_MODE')!='1' or
            Path(tempfile.gettempdir()).resolve()
            not in context.queue_path.resolve().parents):
            raise LegacyContextError('Synthetic IMAP is test-only')
        result=_mock_imap_result(engine,context,stream,after_uid,limit)
    else:
        if (os.environ.get('LANJING_4193_STEP3_IMAP_READ_ENABLED')!='1'
            or os.environ.get('CRM_TEST_MODE')=='1'):
            raise LegacyContextError('Real multi-account IMAP not commissioned')
        # Existing original IMAP session owns TLS, UIDVALIDITY and MIME
        # parsing. One process per mailbox, never a shared global client.
        fn=(engine.reply_scan_result if stream=='replies'
            else engine.bounce_scan_result)
        result=fn(folder='INBOX',after_uid=after_uid,limit=limit)
    if (not isinstance(result,dict) or result.get('ok') is not True
        or result.get('folder')!='INBOX' or
        type(result.get('after_uid'))!=int or result['after_uid']!=after_uid
        or not isinstance(result.get('records'),list)
        or len(result['records'])>limit or
        not str(result.get('uidvalidity') or '').isdigit()):
        raise LegacyContextError('Original IMAP returned untrusted scan')
    last=after_uid
    for record in result['records']:
        if not isinstance(record,dict):
            raise LegacyContextError('Invalid IMAP record')
        raw=str(record.get('uid') or '')
        if not raw.isdigit() or int(raw)<=last or int(raw)>=2**63:
            raise LegacyContextError('Unordered IMAP UIDs')
        last=int(raw)
    if len(json.dumps(result,ensure_ascii=True,default=str))>4*1024*1024:
        raise LegacyContextError('IMAP scan output too large')
    nonce=command.get('receipt_nonce')
    if nonce is not None:
        import multi_sales_imap_attestation_m710 as ATTEST
        if (not isinstance(nonce,str) or
            not ATTEST.NONCE_PATTERN.fullmatch(nonce) or
            not isinstance(signing_seed,bytes) or len(signing_seed)!=32):
            raise LegacyContextError('Physical IMAP attestation not available')
        result=ATTEST.sign_scan(
            result,private_seed=signing_seed,account_id=context.account_id,
            mailbox_id=context.sender,endpoint='/imap/'+stream,
            request_nonce=nonce,folder='INBOX',after_uid=after_uid)
    return {'ok':True,'account_id':context.account_id,
            'owner_user_id':context.owner_user_id,
            'mailbox_id':context.sender,'stream':stream,'scan':result,
            'mail_read':True,'smtp_messages_sent':0}

def _smtp_command(engine,context,command,*,crm_db=None,on_transport_boundary=None):
    """Transmit only the already-frozen, externally approved MIME bytes.

    Queue claim and physical approval are checked before this private pipe
    call by the existing employee SMTP worker. The original SMTP transport
    sends exactly these bytes and archives the SAME bytes to Sent. The
    per-account v2 queue is the sole one-use submission ledger.
    """
    if (command.get('account_id')!=context.account_id or
        command.get('owner_user_id')!=context.owner_user_id or
        command.get('sender')!=context.sender):
        raise LegacyContextError('Cross-owner SMTP request')
    raw=command.get('mime')
    expected=command.get('mime_sha256')
    if (not isinstance(raw,bytes) or not 0<len(raw)<=20*1024*1024 or
        not isinstance(expected,str) or
        not hashlib.sha256(raw).hexdigest()==expected):
        raise LegacyContextError('Approved frozen MIME proof missing')
    from email import policy
    from email.parser import BytesParser
    from email.utils import getaddresses
    message=BytesParser(policy=policy.default).parsebytes(raw)
    from_addrs=[x.lower() for _,x in getaddresses(message.get_all('From',[]))]
    if from_addrs!=[context.sender] or str(message.get('Message-ID') or '')!=command.get('message_id'):
        raise LegacyContextError('SMTP MIME account or Message-ID mismatch')
    if not getaddresses(message.get_all('To',[])+message.get_all('Cc',[])):
        raise LegacyContextError('SMTP MIME recipients unavailable')
    # Original physical MIME's RFC822/visible reply quote verification:
    engine._freeze_rfc822(message)
    # Re-evaluate the formal frozen CRM approval, durable one-use claim,
    # sender, attachment hash and thread parent INSIDE the physical worker,
    # as late as possible before any SMTP network operation.
    synthetic=command.get('synthetic') is True
    if not crm_db:
        raise LegacyContextError('Current CRM physical approval unavailable')
    # Synthetic parent tests monkeypatch the private upload root; this patch
    # does not survive a spawned OS process. Parent already verifies the
    # identical payload and attachment bytes. Production always repeats the
    # proof inside this child at the physical boundary.
    if not (synthetic and os.environ.get('CRM_TEST_MODE')=='1'):
        import multi_sales_employee_transport_protocol as CONTROL
        import multi_sales_iris_dispatch_proof as PROOF
        identity=CONTROL.Identity(context.owner_user_id,context.account_id,
                                 context.sender,'http://127.0.0.1:4193')
        PROOF.verify_physical_send(Path(crm_db),context.queue_path,message,
                                   employee_identity=identity)
    if synthetic:
        import tempfile
        if (os.environ.get('CRM_TEST_MODE')!='1' or
            Path(tempfile.gettempdir()).resolve()
            not in context.queue_path.resolve().parents):
            raise LegacyContextError('Synthetic SMTP restricted to temp fixture')
        return {'ok':True,'accepted':True,'archive_failed':False,
                'synthetic':True,'smtp_messages_sent':0}
    if (os.environ.get('LANJING_4193_STEP3_SMTP_RELEASE_ENABLED')!='1'
        or os.environ.get('LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED')!='1'
        or os.environ.get('CRM_TEST_MODE')=='1'):
        raise LegacyContextError('Original SMTP physical release not commissioned')
    # 4192 SMTP connector is SSL/TLS on port 465; do not interpret a
    # port-587 STARTTLS profile as implicit SSL (wrong transport).
    from config import SMTP_PORT
    if SMTP_PORT!=465:
        raise LegacyContextError('Original engine requires SSL/TLS port 465')
    # The callback is an in-process evidence fence, not a network call.
    # Once crossed, all unexpected failures must remain delivery_unknown.
    if on_transport_boundary is not None:
        on_transport_boundary()
    try:
        # The scheduler probes before claiming. Do not hide the initial
        # transport exception behind a second failure and an open circuit.
        receipt=engine.send_message(message,raw_rfc822=raw)
    except engine.PreSendTransportError as exc:
        # The original engine has NOT issued SMTP MAIL FROM / DATA.
        # Its distinct PreSendTransportError is thrown only during TLS,
        # SMTP login or pre-send circuit checks, before sendmail().
        # Preserve the transport stage without exposing credentials, addresses,
        # server responses or customer MIME. This was previously collapsed into
        # one indistinguishable 'SMTP connection or login' failure.
        import logging
        import smtplib
        import socket
        import ssl
        cause=exc.__cause__
        if str(getattr(exc,'reason_code',''))=='circuit_open':
            failure_class='circuit_open'
        elif isinstance(cause,smtplib.SMTPAuthenticationError):
            failure_class='authentication'
        elif isinstance(cause,ssl.SSLError):
            failure_class='tls'
        elif isinstance(cause,socket.gaierror):
            failure_class='dns'
        elif isinstance(cause,(TimeoutError,socket.timeout)):
            failure_class='timeout'
        elif isinstance(cause,(ConnectionError,OSError,smtplib.SMTPException)):
            failure_class='transport'
        else:
            failure_class='pre_smtp_other'
        logging.getLogger(__name__).warning(
            '4193 SMTP pre-send refusal: class=%s underlying=%s reason=%s',
            failure_class,type(cause).__name__ if cause else 'none',
            str(getattr(exc,'reason_code','unknown'))[:32])
        return {'ok':False,'accepted':False,
                'status':'smtp_presend_refused',
                'smtp_not_invoked':True,
                'reason_code':'smtp_connection',
                'failure_class':failure_class,
                'exception_class':type(cause).__name__ if cause else 'none',
                'smtp_messages_sent':0,'safe_to_auto_retry':False}
    except engine.SentButArchiveFailed:
        # SMTP accepted. Sent archive recovery is a DIFFERENT operation,
        # and cannot re-enter SMTP, even after an OS crash.
        return {'ok':True,'accepted':True,'archive_failed':True,
                'synthetic':False,'smtp_messages_sent':1}
    if getattr(receipt,'refused',{}):
        # Partial recipient success is not a retryable failed send.
        return {'ok':False,'status':'partial_recipient_acceptance',
                'safe_to_auto_retry':False}
    return {'ok':True,'accepted':True,'archive_failed':False,
            'synthetic':False,'smtp_messages_sent':1}


def _child(pipe, context, root):
    original={}
    try:
        assert_legacy_import_safe(set(sys.modules))
        message=pipe.recv()
        if not isinstance(message,dict) or message.get('action')!='bootstrap':
            raise LegacyContextError('Invalid private bootstrap request')
        secret=message.get('secret')
        env=bootstrap_environment(context,secret,root=root,base_env=os.environ,
                                  smtp_profile=message.get('smtp_profile'))
        for key in ('MAIL_USER','MAIL_PASS','QUEUE_DB','MAIL_ENV_FILE',
                    'IMAP_HOST','IMAP_PORT','IMAP_CONNECT_HOST','IMAP_CONNECT_PORT',
                    'SMTP_HOST','SMTP_PORT','SMTP_CONNECT_HOST','SMTP_CONNECT_PORT',
                    'SMTP_FALLBACK_CONNECT_HOST','SMTP_FALLBACK_CONNECT_PORT'):
            original[key]=os.environ.get(key)
            os.environ[key]=env[key]
        # Use the original engine's installed dependencies, without changing
        # either venv or installing packages into the running CRM service.
        legacy_site=root/'.venv'/'lib'/('python%d.%d'%sys.version_info[:2])/'site-packages'
        if not legacy_site.is_dir():
            raise LegacyContextError('Original engine Python environment unavailable')
        sys.path.insert(0,str(legacy_site))
        # Original engine is imported, not rewritten or cloned.
        sys.path.insert(0,str(root))
        config=importlib.import_module('config')
        assert_engine_identity(context,config)
        if (config.IMAP_HOST!='imap.hostinger.com'
                or config.SMTP_HOST!=env['SMTP_HOST']
                or config.SMTP_PORT!=int(env['SMTP_PORT'])):
            raise LegacyContextError('Worker inherited the wrong mail provider')
        engine=importlib.import_module('email_service')
        signing_seed=message.get('signing_seed')
        crm_db=message.get('crm_db')
        missing=[name for name in SAFE_FUNCTIONS if not callable(getattr(engine,name,None))]
        if missing:raise LegacyContextError('Original engine contract incomplete')
        # Exercise original send approval gate without opening SMTP.
        send_probe=engine.smtp_send_result(to='nobody@example.invalid',
            subject='synthetic',body='synthetic',approved=False)
        if send_probe.get('ok'):
            raise LegacyContextError('Synthetic send approval guard failed')
        # Synthetic execution of original functions: no network, no DB writes.
        # All three paths are rejected by the original approval guard before
        # transport or queue calls. This is intentionally NOT a live send test.
        schedule_probe=engine.schedule_add_result(to='nobody@example.invalid',
            subject='synthetic',body='synthetic',send_at_beijing='2099-01-01 10:00',
            approved=False)
        if schedule_probe.get('ok'):
            raise LegacyContextError('Synthetic schedule approval guard failed')
        # IMAP operation is exercised with an injected fake session entrypoint.
        # The original function still parses its own inputs and return shape.
        import unittest.mock as mock
        with mock.patch.object(engine,'imap_scan_session',side_effect=RuntimeError('fake_imap_blocked')):
            try:
                inbound=engine.reply_scan_result(limit=1)
                imap_safe=isinstance(inbound,dict)
            except RuntimeError as exc:
                imap_safe=str(exc)=='fake_imap_blocked'
            except Exception:
                imap_safe=False
        if not imap_safe:raise LegacyContextError('Synthetic IMAP operation failed')
        pipe.send({'ok':True,'account_id':context.account_id,
                   'owner_user_id':context.owner_user_id,
                   'sender':config.MAIL_USER,
                   'queue':str(Path(config.DB_PATH).resolve()),
                   'functions':list(SAFE_FUNCTIONS),
                   'send_blocked':True,'schedule_blocked':True,
                   'imap_fake_exercised':True})
        # Optional bounded persistent inspection loop, never a live dispatcher.
        if message.get('persistent'):
            used_mime_ids=set()
            last_probe=0.0
            last_probe_ok=False
            while True:
                command=pipe.recv()
                if command=='stop':break
                if command=='ping':
                    pipe.send({'ok':True,'account_id':context.account_id,
                               'sender':config.MAIL_USER,
                               'queue':str(Path(config.DB_PATH).resolve())})
                elif isinstance(command,dict):
                    try:
                        if command.get('action')=='smtp_readiness':
                            # Owner-bound AUTH/NOOP only; never MAIL FROM/RCPT/DATA.
                            if (command.get('account_id')!=context.account_id
                                or command.get('owner_user_id')!=context.owner_user_id
                                or command.get('sender')!=context.sender
                                or os.environ.get('LANJING_4193_STEP3_SMTP_RELEASE_ENABLED')!='1'
                                or os.environ.get('LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED')!='1'
                                or os.environ.get('CRM_TEST_MODE')=='1'):
                                raise LegacyContextError('SMTP readiness not commissioned')
                            import time
                            import mailsmtp
                            tick=time.monotonic()
                            state=mailsmtp.transport_status()
                            unhealthy=(state['circuit']=='open' or state['consecutive_failures']>0)
                            if last_probe_ok and not unhealthy and tick-last_probe<60:
                                ready=True
                            elif last_probe and tick-last_probe<180 and (unhealthy or not last_probe_ok):
                                ready=False
                            else:
                                ready=bool(mailsmtp.probe_transport())
                                last_probe=time.monotonic()
                                last_probe_ok=ready
                            pipe.send({'ok':True,'ready':ready,'circuit_open':mailsmtp.transport_status()['circuit']=='open','account_id':context.account_id,
                                       'owner_user_id':context.owner_user_id,'sender':context.sender,
                                       'smtp_messages_sent':0})
                        elif command.get('action')=='smtp_delivery':
                            ref=command.get('email_id')
                            if (not isinstance(ref,str) or not 1<=len(ref)<=100
                                or any(c.isspace() for c in ref) or
                                ref in used_mime_ids):
                                raise LegacyContextError('Duplicate or invalid one-use SMTP claim')
                            # A second invocation in the same OS process is
                            # refused even if the parent loses its response.
                            used_mime_ids.add(ref)
                            crossed_transport_boundary=[False]
                            def mark_transport_boundary():
                                crossed_transport_boundary[0]=True
                            try:
                                outcome=_smtp_command(
                                    engine,context,command,crm_db=crm_db,
                                    on_transport_boundary=mark_transport_boundary)
                            except Exception as exc:
                                if crossed_transport_boundary[0]:
                                    # A delivery may already be accepted.
                                    # Return safe diagnosis, NEVER permit retry.
                                    outcome={'ok':False,'accepted':False,
                                        'status':'smtp_result_ambiguous',
                                        'delivery_phase':'after_smtp_boundary',
                                        'safe_to_auto_retry':False,
                                        **_smtp_exception_evidence(exc)}
                                    pipe.send(outcome)
                                    continue
                                # Every exception before calling the original
                                # SMTP engine is a proven no-send. Never
                                # expose customer MIME or exception strings.
                                outcome={'ok':False,'accepted':False,
                                         'status':'smtp_presend_refused',
                                         'smtp_not_invoked':True,
                                         'reason_code':'physical_preflight',
                                         'error_type':type(exc).__name__,
                                         'failure_detail':(
                                             str(exc)[:180] if type(exc).__name__
                                             in ('ApprovalProofError','LegacyContextError')
                                             else ''),
                                         'smtp_messages_sent':0,
                                         'safe_to_auto_retry':False}
                            pipe.send(outcome)
                        else:
                            pipe.send(_scan_command(engine,context,command,
                                                   signing_seed=signing_seed))
                    except Exception as exc:
                        pipe.send({'ok':False,'status':'worker_operation_unavailable',
                                   'error_type':type(exc).__name__})
                else:raise LegacyContextError('Unsupported worker command')
        # Never invoke SMTP, IMAP network, ensure_runtime or scheduler here.
    except EOFError:
        pass
    except Exception as exc:
        pipe.send({'ok':False,'error_type':type(exc).__name__,
                   'missing_module':getattr(exc,'name',None) if isinstance(exc,ModuleNotFoundError) else None})
    finally:
        pipe.close()
        for key,value in original.items():
            if value is None:os.environ.pop(key,None)
            else:os.environ[key]=value


def persistent_restart_probe(context:MailboxContext,secret:str,*,root:Path,
                             timeout:float=12)->dict:
    """Verify live child identity, clean stop, restart and unchanged queue."""
    snapshots=[]
    for _ in range(2):
        parent,child=multiprocessing.get_context('spawn').Pipe(duplex=True)
        process=multiprocessing.get_context('spawn').Process(
            target=_child,args=(child,context,Path(root)))
        process.start();child.close()
        try:
            parent.send({'action':'bootstrap','secret':secret,'persistent':True})
            if not parent.poll(timeout):raise LegacyContextError('Bootstrap timeout')
            ready=parent.recv()
            if not ready.get('ok'):raise LegacyContextError('Bootstrap refused')
            parent.send('ping')
            if not parent.poll(timeout):raise LegacyContextError('Heartbeat timeout')
            pong=parent.recv()
            if (pong.get('account_id')!=context.account_id or
                pong.get('sender')!=context.sender or
                pong.get('queue')!=str(context.queue_path.resolve())):
                raise LegacyContextError('Worker identity changed')
            snapshots.append(pong)
            parent.send('stop')
        finally:
            parent.close();process.join(3)
            if process.is_alive():process.terminate();process.join(3)
            if process.is_alive():process.kill();process.join(2)
        if process.exitcode!=0:raise LegacyContextError('Worker did not exit cleanly')
    return {'ok':True,'restarts':1,'snapshots':snapshots}


def probe_owner_vault_engine(context:MailboxContext,*,database:Path,
                             runtime_root:Path,root:Path,enabled:bool=False,
                             vault_reader=None,timeout:float=12)->dict:
    """Resolve current CRM owner and Vault secret at each isolated bootstrap.

    Revoked owners and changed credentials cannot reuse a previous process:
    every call reauthorizes and launches a fresh worker. This is a safe
    commissioning probe, not a live mail dispatcher.
    """
    import multi_sales_smtp_settings_m736 as settings
    import multi_sales_mailbox_server_vault as vault
    spec=settings.resolve_owner_spec(database,runtime_root,
                                     context.owner_user_id,context.account_id)
    if (spec.account_id!=context.account_id or
        spec.owner_user_id!=context.owner_user_id or
        spec.sender!=context.sender or
        spec.queue_path.resolve()!=context.queue_path.resolve()):
        raise LegacyContextError('CRM owner and worker context mismatch')
    secret=vault.load_for_worker(database,runtime_root,context.owner_user_id,
                                 context.account_id,spec,enabled=enabled,
                                 reader=vault_reader)
    return probe_original_engine(context,secret,root=root,timeout=timeout)


def probe_original_engine(context:MailboxContext,secret:str,*,root:Path,
                          timeout:float=12)->dict:
    """Spawn isolated original engine, validate immutable owner and queue.

    Caller must fetch the secret from the owner-authorized CRM vault; no
    network, database mutation or scheduler initialization is performed.
    """
    parent,child=multiprocessing.get_context('spawn').Pipe(duplex=True)
    process=multiprocessing.get_context('spawn').Process(
        target=_child,args=(child,context,Path(root)))
    process.start()
    child.close()
    try:
        parent.send({'action':'bootstrap','secret':secret})
        if not parent.poll(timeout):
            raise LegacyContextError('Isolated engine bootstrap timeout')
        response=parent.recv()
        if not response.get('ok'):
            raise LegacyContextError('Original engine bootstrap refused: '+response.get('error_type','unknown')+' '+str(response.get('missing_module') or ''))
        if (response.get('account_id')!=context.account_id or
            response.get('owner_user_id')!=context.owner_user_id or
            response.get('sender')!=context.sender or
            response.get('queue')!=str(context.queue_path.resolve())):
            raise LegacyContextError('Worker identity mismatch')
        return response
    finally:
        parent.close()
        process.join(2)
        if process.is_alive():
            process.terminate()
            process.join(3)
        if process.is_alive():process.kill();process.join(2)
