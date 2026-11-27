"""Signed account-isolated original-engine Sent evidence over unified 4193.

Read-only exact Message-ID/nonce; cannot send SMTP or modify CRM.
"""
from __future__ import annotations

import json
import os
import sqlite3

import httpx

import multi_sales_mail_hub_m658 as HUB
import multi_sales_step3_http as IMAP
import multi_sales_sent_attestation as SENT


class SentEvidenceDenied(ValueError):
    pass


def fetch(conn:sqlite3.Connection,row:dict,nonce:str,criterion:str,
          *,transport=None,key=None):
    account=row.get('mailbox_account_id')
    owner=row.get('sales_owner_user_id')
    if (not account or not owner or not isinstance(criterion,str)
            or not SENT.MESSAGE_ID_CRITERION.fullmatch(criterion)
            or not isinstance(nonce,str)
            or not IMAP.ATTEST.NONCE_PATTERN.fullmatch(nonce)):
        raise SentEvidenceDenied('Invalid Sent lookup')
    try:
        registry=HUB._mailbox(conn,owner,account)
    except (HUB.MailHubRegistryError,HUB.MailHubAuthError) as exc:
        raise SentEvidenceDenied('Account owner not verified') from exc
    if registry['transport_key']!='http://127.0.0.1:4193':
        raise SentEvidenceDenied('Sender not bound to unified 4193')
    if key is not None and os.environ.get('CRM_TEST_MODE')!='1':
        raise SentEvidenceDenied('Synthetic key rejected')
    content=json.dumps({'folder':'Sent',
        'message_id':criterion[len('HEADER Message-ID "'):-1],
        'receipt_nonce':nonce},separators=(',',':')).encode('ascii')
    target=IMAP.target(account,'sent')
    headers=IMAP.signed_headers(account,owner,'sent',content,key=key)
    try:
        with httpx.Client(transport=transport,trust_env=False,
                          timeout=30,follow_redirects=False) as client:
            res=client.post('http://127.0.0.1:4193'+target,
                            content=content,headers=headers)
        if res.status_code!=200 or len(res.content)>1024*1024:
            raise SentEvidenceDenied('Physical Sent proof unavailable')
        data=res.json()
    except (httpx.HTTPError,ValueError,TypeError) as exc:
        raise SentEvidenceDenied('Physical Sent proof unavailable') from exc
    return data
