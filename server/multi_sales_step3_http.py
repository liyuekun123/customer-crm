"""Signed 4193 ingress to account-isolated original 4192 IMAP engines.

Private loopback only; Vault credentials stay inside the worker bootstrap.
No customer writes, flags, scheduler or SMTP. Reuses M710 physical IMAP
scan attestations and the existing CRM inbound pipeline's cursor receipts.
"""
from __future__ import annotations
import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
from pathlib import Path

import httpx
from starlette.responses import JSONResponse

import multi_sales_mail_hub_m658 as HUB
import multi_sales_imap_attestation_m710 as ATTEST
import multi_sales_sent_attestation as SENT_ATTEST
import multi_sales_smtp_vault_m737 as VAULT
import multi_sales_step3_imap_keys as KEYS
from multi_sales_mailbox_runtime_pool import RuntimeDenied

DOMAIN=b'lanjing.4193.step3.imap-http.v1\x00'
PREFIX='/_internal/mailboxes/'
OPERATIONS=frozenset(('replies','bounces','bootstrap','thread','history','sent'))
LIVE_ENV='LANJING_4193_STEP3_IMAP_READ_ENABLED'
SYNTHETIC_ENV='LANJING_4193_STEP3_SYNTHETIC_IMAP_ENABLED'
MAX_BODY=4096
NO_STORE=HUB.NO_STORE

class Stage3AuthDenied(ValueError):pass

def target(account,stream):
    HUB.target(account)
    if stream not in OPERATIONS:raise Stage3AuthDenied('Unsupported IMAP operation')
    return PREFIX+account+'/step3/imap/'+stream

def _mac(path,actor,stamp,raw,*,key=None):
    if not HUB.USERS.fullmatch(actor or '') or len(raw)>MAX_BODY:
        raise Stage3AuthDenied('Invalid scoped IMAP envelope')
    root=VAULT.master_key(create=False) if key is None else key
    if not isinstance(root,bytes) or len(root)<32:
        raise Stage3AuthDenied('IMAP signing root unavailable')
    scoped=hmac.new(root,DOMAIN,hashlib.sha256).digest()
    message=('POST\n'+path+'\n'+actor+'\n'+str(stamp)+'\n'+
             hashlib.sha256(raw).hexdigest()).encode('ascii')
    return hmac.new(scoped,message,hashlib.sha256).hexdigest()

def signed_headers(account,actor,stream,raw,*,timestamp=None,key=None):
    path=target(account,stream)
    stamp=int(time.time()) if timestamp is None else int(timestamp)
    return {'x-lanjing-step3-actor':actor,
            'x-lanjing-step3-time':str(stamp),
            'x-lanjing-step3-mac':_mac(path,actor,stamp,raw,key=key)}

def authenticate(method,path,headers,raw,*,now=None,key=None):
    match=re.fullmatch(
        r'/_internal/mailboxes/([A-Za-z0-9_-]{1,100})/step3/imap/([a-z]+)',path)
    if method!='POST' or not match or len(raw)>MAX_BODY:
        raise Stage3AuthDenied('Invalid private method or path')
    account,stream=match.groups()
    if target(account,stream)!=path:
        raise Stage3AuthDenied('Unsupported signed route')
    stamp=headers.get('x-lanjing-step3-time','')
    actor=headers.get('x-lanjing-step3-actor','')
    if (not re.fullmatch(r'[0-9]{10,12}',str(stamp)) or
        abs(int(time.time() if now is None else now)-int(stamp))>30):
        raise Stage3AuthDenied('Expired IMAP caller signature')
    expected=_mac(path,actor,int(stamp),raw,key=key)
    if not hmac.compare_digest(
        expected,str(headers.get('x-lanjing-step3-mac',''))):
        raise Stage3AuthDenied('Invalid IMAP caller signature')
    return actor,account,stream

def parse(raw,stream):
    if not isinstance(raw,bytes) or not raw or len(raw)>MAX_BODY:
        raise Stage3AuthDenied('Invalid IMAP payload size')
    try: data=json.loads(raw)
    except (ValueError,UnicodeError,TypeError):
        raise Stage3AuthDenied('Invalid IMAP payload') from None
    if (not isinstance(data,dict) or
        data.get('folder')!=('Sent' if stream=='sent' else 'INBOX')):
        raise Stage3AuthDenied('Only read-only INBOX is commissioned')
    if stream in ('replies','bounces'):
        if set(data)!={'folder','after_uid','limit','receipt_nonce'}:
            raise Stage3AuthDenied('Invalid IMAP incremental scan shape')
        if (type(data['after_uid'])!=int or not 0<=data['after_uid']<2**63-1
            or type(data['limit'])!=int or not 1<=data['limit']<=25
            or not isinstance(data['receipt_nonce'],str)
            or not ATTEST.NONCE_PATTERN.fullmatch(data['receipt_nonce'])):
            raise Stage3AuthDenied('Invalid UID cursor or nonce')
    elif stream=='bootstrap':
        if (set(data)!={'folder','lookback'} or type(data['lookback'])!=int
            or not 1<=data['lookback']<=25):
            raise Stage3AuthDenied('Invalid IMAP bootstrap shape')
    elif stream in ('thread','history'):
        if (set(data)!={'folder','message_id'} or
            not isinstance(data['message_id'],str) or
            not 3<=len(data['message_id'])<=254 or
            any(x in data['message_id'] for x in ('\r','\n','"','\\'))):
            raise Stage3AuthDenied('Invalid Message-ID lookup')
    elif stream=='sent':
        if (data.get('folder')!='Sent' or
            set(data)!={'folder','message_id','receipt_nonce'} or
            not isinstance(data.get('receipt_nonce'),str) or
            not ATTEST.NONCE_PATTERN.fullmatch(data['receipt_nonce']) or
            not isinstance(data.get('message_id'),str) or
            not SENT_ATTEST.MESSAGE_ID_CRITERION.fullmatch(
                'HEADER Message-ID "'+data['message_id']+'"')):
            raise Stage3AuthDenied('Sent proof needs an exact Message-ID and nonce')
    return data

async def handle(request,*,database:Path,runtime_root:Path,pool,pin_file:Path,
                 test_key=None,enabled=None):
    if request.client and request.client.host not in ('127.0.0.1','::1','testclient'):
        return JSONResponse({'ok':False,'status':'loopback_only'},status_code=403,
                            headers=NO_STORE)
    if request.headers.get('content-length'):
        try:
            if int(request.headers['content-length'])>MAX_BODY:
                return JSONResponse({'ok':False,'status':'too_large'},
                                    status_code=413,headers=NO_STORE)
        except (TypeError,ValueError):
            return JSONResponse({'ok':False,'status':'invalid_request'},
                                status_code=400,headers=NO_STORE)
    raw=await request.body()
    try:
        actor,account,stream=authenticate(
            request.method,request.url.path,
            {k.lower():v for k,v in request.headers.items()},raw,key=test_key)
        data=parse(raw,stream)
        registry=HUB.inspect_readonly(database,actor,account)
        sender=registry['mailbox_id']
    except (Stage3AuthDenied,HUB.MailHubRegistryError,HUB.MailHubAuthError,
            VAULT.VaultUnavailable,OSError,sqlite3.Error):
        return JSONResponse({'ok':False,'status':'not_authorized'},
                            status_code=401,headers=NO_STORE)
    if enabled is None:
        enabled=os.environ.get(LIVE_ENV)=='1'
    synthetic=(os.environ.get('CRM_TEST_MODE')=='1' and
               os.environ.get(SYNTHETIC_ENV)=='1')
    if not enabled or (os.environ.get('CRM_TEST_MODE')=='1' and not synthetic):
        return JSONResponse({'ok':False,'status':'imap_not_commissioned'},
                            status_code=423,headers=NO_STORE)
    try:
        if stream=='sent':
            # Sent is evidence-only, not an IMAP cursor.  The returned
            # original-engine MIME metadata is signed with the same pinned
            # account key as the inbound IMAP stream, with a fresh nonce.
            pinned=ATTEST.load_pin(pin_file,account)
            if (not pinned or pinned!=KEYS.public_key(account,actor,sender)
                    or not ATTEST.signing_required(pin_file,account)):
                return JSONResponse({'ok':False,'status':'sent_pin_not_commissioned'},
                                    status_code=423,headers=NO_STORE)
            criterion='HEADER Message-ID "'+data['message_id']+'"'
            from starlette.concurrency import run_in_threadpool
            outcome=await run_in_threadpool(
                pool.inspect_imap,actor,account,operation='imap_history',
                params={'folder':'Sent','criterion':criterion,'limit':3},
                enabled=True,synthetic=synthetic)
            result=SENT_ATTEST.sign(
                outcome['result'],private_seed=KEYS.derive_seed(account,actor,sender),
                account_id=account,mailbox_id=sender,
                nonce=data['receipt_nonce'],criterion=criterion)
            return JSONResponse(result,headers=NO_STORE)
        if stream in ('replies','bounces'):
            pinned=ATTEST.load_pin(pin_file,account)
            derived=KEYS.public_key(account,actor,sender)
            if (pinned!=derived or
                not ATTEST.signing_required(pin_file,account)):
                return JSONResponse({'ok':False,'status':'imap_pin_not_commissioned'},
                                    status_code=423,headers=NO_STORE)
            from starlette.concurrency import run_in_threadpool
            outcome=await run_in_threadpool(
                pool.scan_inbox,actor,account,stream=stream,
                after_uid=data['after_uid'],limit=data['limit'],
                receipt_nonce=data['receipt_nonce'],synthetic=synthetic,enabled=True)
            scan=outcome['scan']
            ATTEST.verify_scan(
                scan,public_b64=pinned,expected_account_id=account,
                expected_mailbox_id=sender,endpoint='/imap/'+stream,
                request_nonce=data['receipt_nonce'],folder='INBOX',
                after_uid=data['after_uid'])
            return JSONResponse(scan,headers=NO_STORE)
        params=({'folder':'INBOX','lookback':data['lookback']}
                if stream=='bootstrap' else
                {'folder':'INBOX','message_id':data['message_id']}
                if stream=='thread' else
                {'folder':'INBOX','criterion':
                 'HEADER Message-ID "'+data['message_id']+'"'})
        from starlette.concurrency import run_in_threadpool
        outcome=await run_in_threadpool(
            pool.inspect_imap,actor,account,operation='imap_'+stream,
            params=params,enabled=True,synthetic=synthetic)
        return JSONResponse(outcome['result'],headers=NO_STORE)
    except (RuntimeDenied,ATTEST.AttestationError,KEYS.Step3SigningDenied,
            VAULT.VaultUnavailable,ValueError,OSError,KeyError):
        return JSONResponse({'ok':False,'status':'imap_operation_unavailable'},
                            status_code=503,headers=NO_STORE)

class Step3InboundTransport:
    """Drop-in owner-bound transport for existing multi_sales_inbound.read_batch.

    Does not touch CRM rows. Existing pipeline controls cursor transactions,
    customer matching, stop-development effects and duplicate receipts.
    """
    def __init__(self,*,database:Path,endpoint='http://127.0.0.1:4193',
                 transport:httpx.BaseTransport|None=None,key=None):
        if endpoint!='http://127.0.0.1:4193':
            raise Stage3AuthDenied('4193 loopback endpoint required')
        self.database=Path(database)
        self.endpoint=endpoint
        self.transport=transport
        self.key=key

    def request(self,conn,owner,account,method,path,payload):
        if method!='POST' or path not in (
            '/imap/bootstrap','/imap/replies','/imap/bounces'):
            raise Stage3AuthDenied('Unapproved CRM IMAP transport operation')
        HUB._mailbox(conn,owner,account)
        stream=path.rsplit('/',1)[1]
        data=dict(payload)
        data['folder']='INBOX'
        if stream=='bootstrap':
            data={'folder':'INBOX','lookback':min(25,int(data.get('lookback',20)))}
        else:
            data['limit']=min(25,int(data.get('limit',25)))
        raw=json.dumps(data,separators=(',',':'),ensure_ascii=True).encode()
        headers=signed_headers(account,owner,stream,raw,key=self.key)
        with httpx.Client(transport=self.transport,trust_env=False,
                          timeout=90,follow_redirects=False) as client:
            response=client.post(self.endpoint+target(account,stream),
                                 content=raw,headers=headers)
        if response.status_code!=200 or len(response.content)>4*1024*1024:
            raise Stage3AuthDenied('Scoped original IMAP transport unavailable')
        result=response.json()
        if result.get('ok') is not True:
            raise Stage3AuthDenied('Scoped original IMAP returned failure')
        return result
