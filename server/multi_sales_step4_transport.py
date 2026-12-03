"""Owner-bound 4180 -> unified 4193 employee mail handoff client.

Only the signed legacy-compatible v2 control protocol is used.  This client
has no SMTP or IMAP credentials, does not perform delivery itself, and never
retries a POST after a possible network acceptance.  OFF until Stage5 releases
the unique writer; synthetic tests use isolated SQLite and MockTransport.
"""
from __future__ import annotations

import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path

import httpx

import email_outbox_service as OUTBOX
import multi_sales_mail_hub_m658 as HUB
import multi_sales_employee_transport_protocol as CONTROL
import multi_sales_smtp_vault_m737 as VAULT

ENABLED='LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED'
ENDPOINT='http://127.0.0.1:4193'


class Step4TransportDenied(ValueError):
    pass


_BEIJING_CLOCK=re.compile(
    r'^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?$')


def same_beijing_instant(remote,approved)->bool:
    """Compare signed v2 queue wall time to the immutable CRM Beijing time.

    4193 persists `YYYY-MM-DD HH:MM:SS` while 4180 may approve
    `YYYY-MM-DD HH:MM`. These represent the SAME instant when seconds
    are zero. Offset-aware dates, malformed clocks and actual changes in
    wall time remain strictly rejected. This does not convert timezones.
    """
    if remote in (None,'') or approved in (None,''):
        return remote in (None,'') and approved in (None,'')
    if not isinstance(remote,str) or not isinstance(approved,str):
        return False
    if not _BEIJING_CLOCK.fullmatch(remote) or not _BEIJING_CLOCK.fullmatch(approved):
        return False
    try:
        return (datetime.fromisoformat(remote.replace('T',' ')) ==
                datetime.fromisoformat(approved.replace('T',' ')))
    except ValueError:
        return False


def selected(conn:sqlite3.Connection,actor:str,email_id:str,*,repository=None)->bool:
    """Read-only feature selection; never auto-upgrade historical Iris jobs."""
    # A matching port alone does not prove the old Iris-only 4193 writer was
    # retired. Stage5 must complete the unique-writer cutover first.
    if (os.environ.get(ENABLED)!='1' or
            (os.environ.get('LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED')!='1'
             and os.environ.get('CRM_TEST_MODE')!='1')):
        return False
    if repository is not None and repository.conn is not conn:raise ValueError("Receipt connection mismatch")
    row=repository.transport_profile(actor,email_id) if repository else conn.execute('''SELECT e.mailbox_account_id,p.transport_key
        FROM email_outbox e JOIN mailbox_transport_profiles p
          ON p.mailbox_account_id=e.mailbox_account_id
        WHERE e.id=? AND e.sales_owner_user_id=?''',
        (email_id,actor)).fetchone()
    return bool(row and row['transport_key']==ENDPOINT)


def _context(conn,actor,email_id,operation,payload=None,*,repository=None):
    if repository is not None and (repository.conn is not conn or operation!="receipt"):
        raise Step4TransportDenied("Receipt-only evidence port required")
    if not selected(conn,actor,email_id,repository=repository):
        raise Step4TransportDenied('Unified account mail client is not commissioned')
    row=repository.owned_mail(actor,email_id) if repository else conn.execute('''SELECT * FROM email_outbox
        WHERE id=? AND sales_owner_user_id=?''',
        (email_id,actor)).fetchone()
    if not row:raise Step4TransportDenied('Personal email unavailable')
    current=dict(row)
    customer=repository.owned_customer(actor,current.get('customer_id')) if repository else conn.execute('''SELECT * FROM customers
        WHERE id=? AND owner_user_id=? AND merged_into IS NULL''',
        (current.get('customer_id'),actor)).fetchone()
    import email_country_policy_exception as COUNTRY_PREF
    if not customer or (customer['excluded'] and not COUNTRY_PREF.eligibility(dict(customer))):
        raise Step4TransportDenied('Customer is no longer assigned to this sender')
    try:
        source=HUB._mailbox(conn,actor,current['mailbox_account_id'],repository=repository.identity_store if repository else None)
        if (source['transport_key']!=ENDPOINT
                or not source['email'].endswith('@lanjingchemical.com')):
            raise Step4TransportDenied('Account origin unavailable')
        identity=CONTROL.Identity(actor,current['mailbox_account_id'],
                                  source['email'],ENDPOINT).validate()
        checked={'identity':identity,'actor':actor,'email_id':email_id,
                 'operation':operation}
        if payload is not None:checked['payload']=payload
        CONTROL.authorize_current(conn,identity,checked,repository=repository)
        return identity,current,checked
    except (HUB.MailHubRegistryError,HUB.MailHubAuthError,
            CONTROL.ControlAuthError,KeyError,TypeError) as exc:
        raise Step4TransportDenied('Owned, approved account source unavailable') from exc


def _key(value):
    # Caller-supplied signing keys exist solely for synthetic tests.
    if value is not None:
        if os.environ.get('CRM_TEST_MODE')!='1' or not isinstance(value,bytes) or len(value)<32:
            raise Step4TransportDenied('Test-only signing key rejected')
        return value
    try:return VAULT.master_key(create=False)
    except VAULT.VaultUnavailable as exc:
        raise Step4TransportDenied('Transport signing root unavailable') from exc


def _request(identity,operation,email_id,payload,*,transport=None,key=None):
    path=CONTROL.target(identity,operation,email_id)
    method='GET' if operation=='receipt' else 'POST'
    body=(b'' if method=='GET' else CONTROL.canonical(
        CONTROL.envelope(identity,operation,email_id,payload),identity))
    headers=CONTROL.signed_headers(
        identity,method,path,identity.owner_user_id,body,_key(key))
    with httpx.Client(transport=transport,trust_env=False,timeout=12,
                      follow_redirects=False) as client:
        res=client.request(method,ENDPOINT+path,content=body,headers=headers)
    if len(res.content)>65536 or res.status_code not in (200,404):
        raise Step4TransportDenied('Authenticated account receipt unavailable')
    try:data=res.json()
    except (TypeError,ValueError) as exc:
        raise Step4TransportDenied('Malformed account receipt') from exc
    if not isinstance(data,dict):
        raise Step4TransportDenied('Malformed account receipt')
    return res.status_code,data


def receipt(conn,actor,email_id,*,transport=None,key=None,repository=None):
    if repository is not None:
        from postgres_recovery_draft_preflight import RecoveryDraftPort
        if (type(repository) is not RecoveryDraftPort or os.environ.get('CRM_TEST_MODE')!='1' or type(transport) is not httpx.MockTransport or key is None):
            raise Step4TransportDenied('Isolated signed receipt fixture required')
    identity,row,_=_context(conn,actor,email_id,'receipt',repository=repository)
    code,data=_request(identity,'receipt',email_id,{},
                       transport=transport,key=key)
    if code==404 and data.get('status')=='not_found':
        return {'ok':True,'found':False,'status':'not_found',
                'email_id':email_id,'safe_to_auto_retry':False}
    if (code!=200 or data.get('ok') is not True
            or data.get('external_id')!=email_id
            or data.get('request_hash')!=row['approved_content_hash']
            or not same_beijing_instant(
                data.get('send_at_beijing'),row['send_at_beijing'])):
        raise Step4TransportDenied('Account receipt does not match CRM approval')
    job=dict(data)
    # Exact moment proven above; downstream frozen-approval validators
    # compare strings, so present the original approved display precision.
    # Never rewrite an unknown or mismatched clock into a trusted one.
    job['send_at_beijing']=row['send_at_beijing'] or ''
    # The v2 queue stores the durable physical state separately from Sent
    # archive evidence. Normalize it into the existing CRM result vocabulary
    # without pretending an unverified archive is a confirmed Sent copy.
    if job['status']=='sent' and job.get('archive_status')=='failed':
        job['status']='sent_archive_failed'
    elif job['status'] in ('delivery_unknown',):
        job['status']='delivery_unconfirmed'
    elif job['status']=='sent' and job.get('archive_status')!='archived':
        job['status']='delivery_unconfirmed'
    if job['status'] not in ('scheduled','pending','sending','sent',
                             'sent_archive_failed','cancelled','failed',
                             'delivery_unconfirmed'):
        raise Step4TransportDenied('Unsupported physical mail result')
    # The new original-engine v2 queue records successful SMTP acceptance as
    # "accepted"; the existing CRM result gate expects "sent" or "partial".
    # This is a vocabulary normalization, NOT delivery proof. The CRM still
    # requires a second, nonce-signed Sent lookup before creating a timeline
    # event or advancing any follow-up task.
    if (job.get('smtp_status')=='accepted'
            and job['status'] in ('sent','sent_archive_failed')
            and job.get('smtp_message_id') and job.get('sent_at')):
        job['smtp_status']='sent'
    return {'ok':True,'found':True,'email_id':email_id,
            'job':job,'safe_to_auto_retry':False}


def enqueue(conn,actor,email_id,payload,*,transport=None,key=None):
    identity,row,_=_context(conn,actor,email_id,'enqueue',payload)
    # An earlier 4180 claim must have set in_flight. Never trust browser
    # payload as the approved original content: regenerate it from CRM.
    try:
        frozen=OUTBOX.mcp_payload(row,include_schedule_time=True,conn=conn)
    except ValueError as exc:
        raise Step4TransportDenied('Current personal SMTP payload validation failed') from exc
    frozen['expected_sender']=identity.sender
    if (payload!=frozen or row['approved_content_hash']!=row['content_hash']):
        raise Step4TransportDenied('Submission changed after human approval')
    try:code,data=_request(identity,'enqueue',email_id,payload,
                           transport=transport,key=key)
    except (httpx.HTTPError,Step4TransportDenied,CONTROL.ControlAuthError):
        # Even a broken response may mean that 4193 durably accepted it.
        return {'ok':False,'status':'needs_reconcile',
                'safe_to_auto_retry':False}
    if (code!=200 or data.get('ok') is not True
            or data.get('external_id')!=email_id
            or data.get('request_hash')!=row['approved_content_hash']
            or not same_beijing_instant(
                data.get('send_at_beijing'),row['send_at_beijing'])
            or data.get('status')!='scheduled' or not data.get('msgid')):
        return {'ok':False,'status':'needs_reconcile',
                'safe_to_auto_retry':False}
    # An ACK never establishes scheduled state locally. Caller must GET
    # authenticated receipt and match the exact immutable intent first.
    return {'ok':True,'status':'ack_only','msgid':data['msgid'],
            'safe_to_auto_retry':False}


def immediate(conn,actor,email_id,payload,*,transport=None,key=None):
    """Single signed one-use immediate reply after persisted in_flight claim."""
    identity,row,_=_context(conn,actor,email_id,'immediate',payload)
    try:
        frozen=OUTBOX.mcp_payload(row,include_schedule_time=False,conn=conn)
    except ValueError as exc:
        raise Step4TransportDenied('Current personal SMTP payload validation failed') from exc
    frozen['send_at_beijing']=''
    frozen['expected_sender']=identity.sender
    if (payload!=frozen or row['send_at_beijing'] or
            not row['reply_to_inbound_id'] or
            row['approved_content_hash']!=row['content_hash']):
        raise Step4TransportDenied('Immediate reply differs from approved parent')
    try:code,data=_request(identity,'immediate',email_id,payload,
                           transport=transport,key=key)
    except (httpx.HTTPError,Step4TransportDenied,CONTROL.ControlAuthError):
        return {'ok':False,'status':'needs_reconcile',
                'safe_to_auto_retry':False}
    if (code!=200 or data.get('ok') is not True
            or data.get('external_id')!=email_id
            or data.get('request_hash')!=row['approved_content_hash']):
        return {'ok':False,'status':'needs_reconcile',
                'safe_to_auto_retry':False}
    return {'ok':True,'status':'ack_only','safe_to_auto_retry':False}


def cancel(conn,actor,email_id,*,transport=None,key=None):
    """One signed cancellation for a previously claimed scheduled job only."""
    intent=conn.execute('''SELECT * FROM personal_email_handoff_intents
      WHERE email_id=? AND sales_owner_user_id=?''',
      (email_id,actor)).fetchone()
    if not intent or intent['state']!='cancel_requested' or not intent['remote_msgid']:
        raise Step4TransportDenied('No persisted cancel_requested intent')
    payload={'external_id':email_id,
             'request_hash':intent['approved_content_hash'],
             'remote_msgid':intent['remote_msgid']}
    identity,_,_=_context(conn,actor,email_id,'cancel',payload)
    try:code,data=_request(identity,'cancel',email_id,payload,
                           transport=transport,key=key)
    except (httpx.HTTPError,Step4TransportDenied,CONTROL.ControlAuthError):
        return {'ok':False,'status':'needs_reconcile',
                'safe_to_auto_retry':False}
    return {'ok':code==200 and data.get('ok') is True,
            'status':'ack_only','safe_to_auto_retry':False}
