"""IMAP-only recovery of independently confirmed outbound mail. Never submits SMTP."""
from __future__ import annotations
import hashlib, imaplib, json, os, re, sqlite3, ssl, stat, tempfile, fcntl
from contextlib import closing
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from email import policy
from email.parser import BytesParser
from email.utils import format_datetime
from pathlib import Path
import multi_sales_sent_mime_digest as MIME

class ArchiveRefused(ValueError): pass

def spool_path(queue, eid):
    if not re.fullmatch(r'EML-\d+', eid): raise ArchiveRefused('Invalid email ID')
    return Path(queue).parent / 'sent_mime_spool' / (eid+'.eml')

def persist_mime(queue, eid, raw):
    target=spool_path(queue,eid)
    directory=target.parent
    directory.mkdir(mode=0o700,exist_ok=True)
    if directory.is_symlink() or stat.S_IMODE(directory.stat().st_mode)&0o077:
        raise ArchiveRefused('Unsafe MIME spool')
    if target.exists():
        if target.is_symlink() or target.read_bytes()!=raw:
            raise ArchiveRefused('Conflicting frozen MIME')
        return
    fd,tmp=tempfile.mkstemp(dir=directory)
    try:
        with os.fdopen(fd,'wb') as f:
            f.write(raw); f.flush(); os.fsync(f.fileno())
        os.link(tmp,target)
        d=os.open(directory,os.O_RDONLY)
        try: os.fsync(d)
        finally: os.close(d)
    finally: os.unlink(tmp)

def prepare(mail, job):
    meta=json.loads(mail['ai_metadata_json'] or '{}')
    proof=meta.get('provider_delivery_reconciliation') or {}
    mid=mail['smtp_message_id'] or mail['email_mcp_msgid']
    if not re.fullmatch(r'<[^\s<>@]+@[^\s<>]+>',mid or ''):
        raise ArchiveRefused('Invalid original Message-ID')
    from email_outbox_service import approval_valid
    if not (mail['status'] in ('sent','sent_archive_failed','delivery_unconfirmed') and approval_valid(mail)
        and mail['approved_content_hash']==mail['content_hash']==job['request_hash']
        and job['external_id']==mail['id'] and job['msgid']==job['smtp_message_id']==mid==mail['email_mcp_msgid']
        and job['mailbox_account_id']==mail['mailbox_account_id']==mail['transport_job_account_id']
        and job['owner_user_id']==mail['sales_owner_user_id'] and job['attempt_count']==1):
        raise ArchiveRefused('Approval, owner or original attempt mismatch')
    provider=(mail['status']=='sent' and mail['delivery_status']=='provider_delivered_correlated'
        and mail['smtp_status']==job['smtp_status']==job['status']=='delivery_unknown'
        and proof.get('version')=='hostinger-owner-delivery-reconcile-v1'
        and proof.get('provider')=='Hostinger' and proof.get('provider_result')=='delivered'
        and proof.get('owner_attested_same_message') is True
        and proof.get('smtp_final_250_observed') is False
        and proof.get('delivered_at_beijing')==mail['sent_at']
        and re.fullmatch(r'[0-9a-f]{64}',proof.get('screenshot_sha256','')))
    accepted=(job['status']=='sent' and job['smtp_status']=='accepted'
        and job['error'] in ('sent_archive_failed','sent_archive_unverified')
        and bool(job['sent_at']) and (
            (mail['status'] in ('sent','sent_archive_failed') and mail['smtp_status']=='sent' and job['sent_at']==mail['sent_at'])
            or (mail['status']=='delivery_unconfirmed' and mail['smtp_status']=='accepted'
                and mail['delivery_status']=='smtp_accepted_archive_unverified'
                and not any(mail[k] for k in ('sent_at','smtp_message_id','crm_event_id')))))
    if not (provider or accepted): raise ArchiveRefused('No independent delivery evidence')
    for a,b in [('to_addr','to_addr'),('cc','cc'),('subject','subject'),('body_text','body'),
                ('body_html','html'),('in_reply_to','in_reply_to')]:
        if (mail[a] or '')!=(job[b] or ''): raise ArchiveRefused('Frozen content mismatch')
    if json.loads(mail['references_json'] or '[]')!=json.loads(job['references_json'] or '[]'):
        raise ArchiveRefused('RFC references mismatch')
    if json.loads(mail['attachments_json'] or '[]')!=json.loads(job['attachments'] or '[]'):
        raise ArchiveRefused('Attachment manifest mismatch')
    payload=json.loads(job['payload_json'])['payload']
    if not (payload['approved'] is True and payload['request_hash']==job['request_hash']
        and payload['expected_sender']==job['sender'] and payload['external_id']==mail['id']):
        raise ArchiveRefused('Signed handoff mismatch')
    return meta

def archive_imap(secret, sender, raw, mid, delivered, connect=imaplib.IMAP4_SSL, *, allow_append=True):
    expected=BytesParser(policy=policy.default).parsebytes(raw)
    with connect('imap.hostinger.com',993,ssl_context=ssl.create_default_context(),timeout=25) as c:
        c.login(sender,secret)
        typ, folders=c.list()
        if typ!='OK': raise ArchiveRefused('Cannot list IMAP folders')
        sent=[]
        for entry in folders or []:
            if not isinstance(entry,bytes): continue
            m=re.match(rb'^\(([^)]*)\)\s+(?:"[^"]*"|NIL)\s+(.+)$',entry)
            if m and b'\\sent' in m[1].lower().split(): sent.append(m[2].decode('ascii'))
        if len(sent)!=1: raise ArchiveRefused('Sent special-use folder not unique')
        folder=sent[0]
        def find():
            if c.select(folder,readonly=True)[0]!='OK': raise ArchiveRefused('Cannot select Sent')
            typ,data=c.uid('search',None,'HEADER','Message-ID','"'+mid+'"')
            if typ!='OK': raise ArchiveRefused('Search failed')
            candidates=(data[0] or b'').split()
            # A negative provider index search alone is not reliable. Check
            # headers independently over the possible internal-date window.
            if not candidates:
                day=(delivered-timedelta(days=1)).date()
                months=('Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec')
                since=f'{day.day:02d}-{months[day.month-1]}-{day.year}'
                typ,rows=c.uid('search',None,'SINCE',since)
                if typ!='OK': raise ArchiveRefused('Fallback Sent search failed')
                candidates=(rows[0] or b'').split()
                if len(candidates)>1000: raise ArchiveRefused('Fallback Sent header scan exceeds safe cap')
                checked=[]
                for i in range(0,len(candidates),100):
                    typ,headers=c.uid('fetch',b','.join(candidates[i:i+100]).decode(),'(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])')
                    if typ!='OK': raise ArchiveRefused('Fallback Sent header fetch failed')
                    count=0
                    for item in headers:
                        if not isinstance(item,tuple): continue
                        count+=1
                        match=re.search(rb'\bUID (\d+)\b',item[0])
                        if not match: raise ArchiveRefused('Missing fallback UID')
                        header=BytesParser(policy=policy.default).parsebytes(item[1],headersonly=True)
                        if str(header.get('Message-ID',''))==mid: checked.append(match[1])
                    if count!=len(candidates[i:i+100]): raise ArchiveRefused('Incomplete fallback Sent scan')
                candidates=checked
            if len(candidates)>10: raise ArchiveRefused('Too many possible Sent duplicates')
            matches=[]
            for uid in candidates:
                typ,parts=c.uid('fetch',uid,'(RFC822.SIZE)')
                if typ!='OK': raise ArchiveRefused('Sent size fetch failed')
                sizes=[re.search(rb'RFC822.SIZE (\d+)',part) for part in parts if isinstance(part,bytes)]
                sizes=[int(m[1]) for m in sizes if m]
                if len(sizes)!=1 or not 0<sizes[0]<=MIME.MAX_MIME_BYTES:
                    raise ArchiveRefused('Missing or oversized Sent MIME')
                typ,parts=c.uid('fetch',uid,'(BODY.PEEK[])')
                if typ!='OK': raise ArchiveRefused('Fetch failed')
                vals=[v[1] for v in parts if isinstance(v,tuple) and isinstance(v[1],bytes)]
                if len(vals)!=1: raise ArchiveRefused('Missing MIME')
                actual=BytesParser(policy=policy.default).parsebytes(vals[0])
                if str(actual.get('Message-ID',''))!=mid: continue
                for hdr in ('From','To','Cc','Subject','In-Reply-To','References'):
                    if str(actual.get(hdr,'')).split()!=str(expected.get(hdr,'')).split():
                        raise ArchiveRefused('Existing Sent headers conflict')
                if MIME.evidence(vals[0])!=MIME.evidence(raw): raise ArchiveRefused('Existing Sent content conflicts')
                matches.append((uid.decode(),hashlib.sha256(vals[0]).hexdigest()))
            if len(matches)>1: raise ArchiveRefused('Duplicate Sent copies')
            return matches
        uids=find()
        appended=False
        if not uids:
            if not allow_append: raise ArchiveRefused('Sent copy not found; read-only verification')
            typ,_=c.append(folder,'(\\Seen)',imaplib.Time2Internaldate(delivered),raw)
            if typ!='OK': raise ArchiveRefused('IMAP APPEND refused')
            appended=True
            uids=find()
        if len(uids)!=1: raise ArchiveRefused('Cannot prove archived MIME')
        return {'folder':folder.strip('"'),'uid':uids[0][0],'verified_mime_sha256':uids[0][1],'appended':appended}

def recover(database,runtime,eid,*,apply=False,verify_only=False):
    import multi_sales_smtp_settings_m736 as SETTINGS
    import multi_sales_mailbox_server_vault as VAULT
    import multi_sales_mail_hub_m658 as HUB
    import multi_sales_employee_transport_protocol as CONTROL
    import multi_sales_employee_smtp_worker as WORKER
    import services as SV
    with closing(sqlite3.connect(Path(database).resolve().as_uri()+'?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row
        row=c.execute('SELECT * FROM email_outbox WHERE id=?',(eid,)).fetchone()
        if row is None: raise ArchiveRefused('Unknown email')
        mail=dict(row)
        manifest=[]
        if json.loads(mail['attachments_json'] or '[]'):
            rec=c.execute('SELECT * FROM personal_email_attachment_receipts WHERE email_id=?',(eid,)).fetchone()
            if not rec or any(rec[k]!=mail[k] for k in ('mailbox_account_id','sales_owner_user_id','approved_by_user_id','approved_content_hash')) or rec['approval_timestamp']!=mail['approved_at']:
                raise ArchiveRefused('Attachment approval receipt mismatch')
            manifest=json.loads(rec['manifest_json'])
            if hashlib.sha256(rec['manifest_json'].encode()).hexdigest()!=rec['manifest_hash'] or [x['path'] for x in manifest]!=json.loads(mail['attachments_json']):
                raise ArchiveRefused('Attachment approval manifest mismatch')
        actor,account=mail['sales_owner_user_id'],mail['mailbox_account_id']
        if mail['status']=='delivery_unconfirmed':
            handoff=c.execute('SELECT * FROM personal_email_handoff_intents WHERE email_id=?',(eid,)).fetchone()
            if (not handoff or handoff['state']!='delivery_unknown'
                or handoff['remote_msgid']!=mail['email_mcp_msgid']
                or handoff['approved_content_hash']!=mail['approved_content_hash']
                or handoff['mailbox_account_id']!=account or handoff['sales_owner_user_id']!=actor):
                raise ArchiveRefused('No original account-bound handoff for accepted mail')
        formal=HUB._mailbox(c,actor,account)
        if formal['verification_status']!='verified' or formal['transport_status']!='ready' or formal['transport_key']!='http://127.0.0.1:4193':
            raise ArchiveRefused('Mailbox not verified')
    spec=SETTINGS.resolve_owner_spec(database,runtime,actor,account)
    with closing(sqlite3.connect(spec.queue_path.resolve().as_uri()+'?mode=ro',uri=True)) as q:
        q.row_factory=sqlite3.Row
        row=q.execute('SELECT * FROM outbox WHERE external_id=?',(eid,)).fetchone()
        if row is None: raise ArchiveRefused('Original queue not found')
        job=dict(row)
    meta=prepare(mail,job)
    if spec.sender!=job['sender']: raise ArchiveRefused('Sender mismatch')
    delivered=datetime.fromisoformat(mail['sent_at'] or job['sent_at']).replace(tzinfo=ZoneInfo('Asia/Shanghai'))
    target=spool_path(spec.queue_path,eid)
    if target.is_file() and not target.is_symlink():
        if stat.S_IMODE(target.stat().st_mode)&0o077 or target.stat().st_size>20*1024*1024: raise ArchiveRefused('Unsafe MIME spool file')
        raw=target.read_bytes(); source='frozen_smtp_wire'
    else:
        if json.loads(job['attachments'] or '[]'): raise ArchiveRefused('Original attachment MIME unavailable')
        ident=CONTROL.Identity(actor,account,spec.sender,'http://127.0.0.1:4193')
        msg=WORKER._mime(ident,dict(job,status='sending'))
        msg['Date']=format_datetime(delivered)
        raw=msg.as_bytes(policy=policy.SMTP); source='reconstructed_from_frozen_approval'
    message=BytesParser(policy=policy.default).parsebytes(raw)
    expected_headers={'From':spec.sender,'To':job['to_addr'],'Cc':job['cc'],'Subject':job['subject'],
        'Message-ID':job['msgid'],'In-Reply-To':job['in_reply_to'],'References':' '.join(json.loads(job['references_json'] or '[]'))}
    if any(str(message.get(k,'')).split()!=str(v or '').split() for k,v in expected_headers.items()):
        raise ArchiveRefused('MIME headers differ from approval')
    if MIME.evidence(raw)!=MIME.approved_evidence(mail,manifest):
        raise ArchiveRefused('MIME evidence mismatch')
    if not apply and not verify_only: return {'id':eid,'source':source,'no_smtp':True,'dry_run':True}
    lock=spec.queue_path.parent/'sent_archive_recovery.lock'
    fd=os.open(lock,os.O_CREAT|os.O_RDWR|getattr(os,'O_NOFOLLOW',0),0o600)
    with os.fdopen(fd,'w') as guard:
        fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
        secret=VAULT.load_for_worker(database,runtime,actor,account,spec,enabled=True)
        result=archive_imap(secret,spec.sender,raw,job['msgid'],delivered,allow_append=not verify_only)
        if verify_only: return {'id':eid,**result,'smtp_reinvoked':False}
        evidence={**result,'source':source,'message_id':job['msgid'],'original_queue_archive_error':job['error'],
                  'mime_sha256':result['verified_mime_sha256'],'smtp_reinvoked':False,
                  'verified_at':datetime.now(timezone.utc).isoformat()}
        with closing(sqlite3.connect(database,timeout=10)) as c:
            c.row_factory=sqlite3.Row
            with c:
                c.execute('BEGIN IMMEDIATE')
                current=dict(c.execute('SELECT * FROM email_outbox WHERE id=?',(eid,)).fetchone())
                meta=prepare(current,job)
                if current['status']=='delivery_unconfirmed':
                    # Only a durable accepted one-use job plus exact independently
                    # verified IMAP copy may take this exceptional terminal path.
                    import email_result_service as RESULTS
                    projected=RESULTS.apply_email_result(c,eid,{
                        'external_id':eid,'request_hash':job['request_hash'],
                        'msgid':job['msgid'],'smtp_message_id':job['msgid'],
                        'smtp_status':'sent','status':'sent','archive_status':'archived',
                        'sent_at':job['sent_at']},_verified_accepted_archive=evidence)
                    if not projected.get('changed') or projected.get('status')!='sent':
                        raise ArchiveRefused('Accepted archive business projection refused')
                meta.pop('sent_archive_recovery_failure',None)
                meta['sent_archive_recovery']=evidence
                if 'provider_delivery_reconciliation' in meta:
                    meta['provider_delivery_reconciliation']['sent_copy_in_imap_verified']=True
                from db import now_str
                c.execute("UPDATE email_outbox SET archive_status='archived',imap_folder=?,imap_uid=?,ai_metadata_json=?,updated_at=? WHERE id=?",
                    (result['folder'],result['uid'],json.dumps(meta,ensure_ascii=False),now_str(),eid))
                if current['status']=='sent_archive_failed':
                    c.execute("UPDATE email_outbox SET status='sent',error=NULL,needs_attention=0 WHERE id=?",(eid,))
                    SV.log_change(c,'email_outbox',eid,'status','sent_archive_failed','sent',reason='Verified Sent archive; no SMTP',actor='sent_archive_recovery',evidence=evidence)
                SV.log_change(c,'email_outbox',eid,'archive_status',current['archive_status'],'archived',
                    reason='IMAP-only Sent recovery, independently verified MIME; no SMTP',actor='sent_archive_recovery',evidence=evidence)
    return {'id':eid,**evidence}


def run_pending(database,runtime,*,limit=3):
    """Bounded Sent-only repair of confirmed delivery; never guesses unknown SMTP."""
    with closing(sqlite3.connect(Path(database).resolve().as_uri()+'?mode=ro',uri=True)) as c:
        ids=[r[0] for r in c.execute("""SELECT id FROM email_outbox
            WHERE mailbox_account_id IS NOT NULL AND (
            (status IN ('sent','sent_archive_failed') AND archive_status IN ('unverified','failed')
            AND (delivery_status='provider_delivered_correlated' OR status='sent_archive_failed'))
            OR (status='delivery_unconfirmed' AND smtp_status='accepted' AND delivery_status='smtp_accepted_archive_unverified'))
            ORDER BY updated_at,id LIMIT 30""")]
    outcomes=[]
    for eid in ids:
        if len(outcomes)>=limit: break
        try:
            result=recover(database,runtime,eid,apply=True)
            outcomes.append(result)
        except (ValueError,OSError,sqlite3.Error,imaplib.IMAP4.error,KeyError,TypeError) as exc:
            # Preserve the original delivery state. Persist a bounded failure
            # diagnostic in the CRM audit and expose an independent alert.
            with closing(sqlite3.connect(database,timeout=5)) as c:
                with c:
                    row=c.execute('SELECT ai_metadata_json,archive_status FROM email_outbox WHERE id=?',(eid,)).fetchone()
                    if row and row[1]!='archived':
                        meta=json.loads(row[0] or '{}')
                        prior=meta.get('sent_archive_recovery_failure',{})
                        meta['sent_archive_recovery_failure']={'attempts':int(prior.get('attempts',0))+1,
                            'last_attempt_at':datetime.now(timezone.utc).isoformat(),
                            'failure_class':type(exc).__name__,'smtp_reinvoked':False}
                        from db import now_str
                        c.execute('UPDATE email_outbox SET ai_metadata_json=?,needs_attention=1,updated_at=? WHERE id=?',
                            (json.dumps(meta,ensure_ascii=False),now_str(),eid))
            outcomes.append({'id':eid,'failed':True,'failure_class':type(exc).__name__})
    return outcomes
