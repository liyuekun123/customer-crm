"""Byte-proven, owner-approved 4192 -> 4193 signature migration.

ONLY an original migrated, never-dispatched Alex first-touch draft whose
stored plain AND HTML content exactly ends with the active, already-authored
LANJING 4192 global signature qualifies. The 4180 owner explicitly approves
the old browser-pinned digest; there is no automatic approval or scheduling.
All mutations occur inside that existing approval SQL transaction.
"""
from __future__ import annotations

import json
import os
import sqlite3

import email_outbox_service as EOS
import multi_sales_mailbox as MAIL
import multi_sales_personal_release_m672 as RELEASE
import multi_sales_sent_parent_proof as SENT_PARENT
from db import now_str

OWNER='usr_alex'
ACCOUNT='mail_alex_lanjing'
ADDRESS='alex@lanjingchemical.com'


def _snapshot_payload(conn,uid,row,*,repository=None):
    if (uid!=OWNER or row.get('sales_owner_user_id')!=uid
            or row.get('mailbox_account_id')!=ACCOUNT
            or row.get('status') not in ('draft','awaiting_approval')
            or row.get('approval_status')=='approved'
            or any(row.get(f) for f in
                   ('sender_identity_hash','signature_snapshot_hash',
                    'approved_content_hash','approved_at','review_held_at',
                    'email_mcp_msgid','smtp_message_id','sent_at',
                    'scheduled_at','crm_event_id','transport_job_account_id'))
            or row.get('reply_to_inbound_id')
            or row.get('content_hash')!=EOS.compute_content_hash(row)):
        return None
    threaded=bool(row.get('in_reply_to')
        or row.get('references_json') not in (None,'','[]'))
    if threaded and not SENT_PARENT.exact_parent(conn,row,repository=repository):
        return None
    try:
        metadata=json.loads(row.get('ai_metadata_json') or '{}')
    except (TypeError,ValueError):
        return None
    migration=metadata.get('step6_migrated_legacy')
    if (not isinstance(migration,dict)
            or migration.get('old_queue_status')!='cancelled'
            or migration.get('original_send_at_beijing')!=row.get('send_at_beijing')
            or not migration.get('approved_content_hash')
            or not migration.get('original_mail_msgid')):
        return None
    # Binding must still describe EXACTLY the content which the old 4192
    # customer approval actually froze, not merely some text bearing the
    # same signature after a later edit.
    generic={**row,'mailbox_account_id':None,'sales_owner_user_id':None,
             'sender_identity_hash':None,'signature_snapshot_hash':None}
    if EOS.compute_content_hash(generic)!=migration['approved_content_hash']:
        return None
    try:
        account=MAIL.bound_employee_identity_mailbox(conn,uid,ACCOUNT,repository=repository.identity if repository else None)
    except MAIL.MailboxIdentityError:
        return None
    if (account['address_normalized']!=ADDRESS or
            account.get('endpoint')!='http://127.0.0.1:4193'
            or not account['enabled']
            or account['verification_status']!='verified'):
        return None
    if repository:
        signature=repository.identity.signature(ACCOUNT)
        existing=signature is not None
        if not signature:signature=repository.legacy_signature()
    else:
        signature=conn.execute('''SELECT signature_text,signature_html,show_logo
           FROM email_account_signatures WHERE account_id=?''',(ACCOUNT,)).fetchone()
        existing=signature is not None
        if not signature:
            signature=conn.execute('''SELECT signature_text,signature_html,show_logo
               FROM email_signature_settings WHERE company_id='LANJING' ''').fetchone()
    if not signature:
        return None
    text=str(signature['signature_text'] or '').strip()
    html=str(signature['signature_html'] or '').strip()
    authored_text=str(row.get('body_text') or '').split(
        SENT_PARENT._QUOTE_TEXT,1)[0].rstrip()
    authored_html=str(row.get('body_html') or '').split(
        '<div class="gmail_quote"',1)[0].split('<blockquote',1)[0]
    if (not text or not html or ADDRESS not in text.lower()
            or 'iris@lanjingchemical.com' in text.lower()
            or 'luokechem.com' in text.lower()
            or not authored_text.endswith('\n\n'+text)
            or authored_html.count(html)!=1):
        return None
    if os.environ.get('CRM_ACTIVE_COMPANY')!='LANJING':
        return None
    return {'text':text,'html':html,'show_logo':int(signature['show_logo']),
            'existing_signature':existing,
            'sender_hash':MAIL.sender_snapshot_hash(account)}


def eligible(conn:sqlite3.Connection,uid:str,row:dict,*,release=None,repository=None,health_reader=None)->bool:
    """Safe, read-only, message-specific UI projection; no side effects."""
    release=release if release is not None else RELEASE.inspect(
        conn,uid,row.get('mailbox_account_id'),repository=repository.identity if repository else None,health_reader=health_reader)
    return bool(_snapshot_payload(conn,uid,row,repository=repository)
        and release['mailbox_identity_ready']
        and release['dispatch_adapter_ready']
        and release['release_flags']['approval']
        and os.environ.get('CRM_OUTBOUND_BRAND')=='lanjing'
        and os.environ.get('CRM_EMPLOYEE_SCOPED_WRITES_ENABLED')=='1'
        and os.environ.get('LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED')=='1'
        and os.environ.get('LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED')=='1')


def bind_in_approval(conn:sqlite3.Connection,uid:str,row:dict,
                     expected_digest:str,*,repository=None,health_reader=None)->dict|None:
    """No return of a physically queued or human-approved draft."""
    if not eligible(conn,uid,row,repository=repository,health_reader=health_reader) or expected_digest!=row['content_hash']:
        return None
    payload=_snapshot_payload(conn,uid,row,repository=repository)
    if payload is None:
        return None
    stamp=now_str()
    if not payload['existing_signature']:
        if repository:
            changed=repository.create_legacy_signature(ACCOUNT,payload,uid,stamp)
        else:
            changed=conn.execute('''INSERT OR IGNORE INTO email_account_signatures
                (account_id,signature_text,signature_html,show_logo,version,
                 updated_by_user_id,updated_at) VALUES (?,?,?,?,?,?,?)''',
                (ACCOUNT,payload['text'],payload['html'],payload['show_logo'],1,
                 uid,stamp)).rowcount
        if changed!=1:
            raise ValueError('Concurrent personal signature created; refresh')
    actual=MAIL.signature_snapshot(conn,ACCOUNT,repository=repository.identity if repository else None)
    after={**row,'sender_identity_hash':payload['sender_hash'],
           'signature_snapshot_hash':actual['snapshot_hash']}
    digest=EOS.compute_content_hash(after)
    if repository:
        updated=repository.bind_legacy_signature(row,uid,expected_digest,after,digest,stamp)
    else:
        updated=conn.execute('''UPDATE email_outbox
            SET sender_identity_hash=?,signature_snapshot_hash=?,
                content_hash=?,updated_at=?
            WHERE id=? AND mailbox_account_id=? AND sales_owner_user_id=?
              AND content_hash=? AND approval_status!='approved'
              AND sender_identity_hash IS NULL AND signature_snapshot_hash IS NULL
              AND approved_content_hash IS NULL AND approved_at IS NULL
              AND scheduled_at IS NULL AND email_mcp_msgid IS NULL
              AND smtp_message_id IS NULL AND sent_at IS NULL''',
            (payload['sender_hash'],actual['snapshot_hash'],digest,stamp,
             row['id'],ACCOUNT,uid,expected_digest)).rowcount
    if updated!=1:
        raise ValueError('Concurrent migrated draft changed; refresh')
    return {**after,'content_hash':digest}
