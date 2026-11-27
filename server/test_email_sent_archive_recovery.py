import unittest,tempfile,os
from pathlib import Path
from email.message import EmailMessage
from email import policy
from datetime import datetime,timezone
from unittest.mock import patch
import email_sent_archive_recovery as R

MID='<test-only@example.invalid>'
def mime(body='approved'):
    m=EmailMessage();m['From']='test@example.invalid';m['To']='buyer@example.invalid'
    m['Subject']='Synthetic';m['Message-ID']=MID;m.set_content(body)
    return m.as_bytes(policy=policy.SMTP)

class IMAP:
    def __init__(self,items=(),fail=False): self.items=list(items);self.append_count=0;self.fail=fail
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def login(self,*args):return 'OK',[]
    def list(self):return 'OK',[b'(\\HasNoChildren \\Sent) "." "INBOX.Sent"']
    def select(self,*a,**k):return 'OK',[b'0']
    def uid(self,op,*args):
        if op=='search': return 'OK',[b' '.join(str(i+1).encode() for i in range(len(self.items)))]
        if args[1]=='(RFC822.SIZE)':
            return 'OK',[f'{args[0].decode()} (RFC822.SIZE {len(self.items[int(args[0])-1])})'.encode()]
        if 'HEADER.FIELDS' in args[1]:
            return 'OK',[(f'{i} (UID {i} BODY[HEADER.FIELDS (MESSAGE-ID)]'.encode(),self.items[int(i)-1]) for i in args[0].split(',')]
        return 'OK',[(b'raw',self.items[int(args[0])-1])]
    def append(self,folder,flags,stamp,raw):
        self.append_count+=1
        if self.fail:return 'NO',[]
        self.items.append(raw);return 'OK',[]

class ArchiveRecoveryTests(unittest.TestCase):
    def run_archive(self,c):
        return R.archive_imap('synthetic','test@example.invalid',mime(),MID,datetime.now(timezone.utc),connect=lambda *a,**k:c)
    def test_append_then_verify_and_dedupe(self):
        c=IMAP();r=self.run_archive(c);self.assertTrue(r['appended']);self.assertEqual(r['uid'],'1')
        r=self.run_archive(c);self.assertFalse(r['appended']);self.assertEqual(c.append_count,1)
    def test_negative_index_uses_header_scan(self):
        c=IMAP([mime()]); original=c.uid
        c.uid=lambda op,*a: ('OK',[b'']) if op=='search' and a[1]=='HEADER' else original(op,*a)
        self.assertFalse(self.run_archive(c)['appended']);self.assertEqual(c.append_count,0)
    def test_duplicate_refused(self):
        c=IMAP([mime(),mime()])
        with self.assertRaises(R.ArchiveRefused):self.run_archive(c)
        self.assertEqual(c.append_count,0)
    def test_same_message_id_wrong_body_refused(self):
        c=IMAP([mime('different')])
        with self.assertRaises(R.ArchiveRefused):self.run_archive(c)
        self.assertEqual(c.append_count,0)
    def test_failed_append_not_success(self):
        c=IMAP(fail=True)
        with self.assertRaises(R.ArchiveRefused):self.run_archive(c)
    def test_frozen_spool(self):
        with tempfile.TemporaryDirectory() as d:
            q=Path(d)/'queue.sqlite';raw=mime()
            R.persist_mime(q,'EML-0001',raw);p=R.spool_path(q,'EML-0001')
            self.assertEqual(p.read_bytes(),raw);self.assertEqual(p.stat().st_mode&0o777,0o600)
            R.persist_mime(q,'EML-0001',raw)
            with self.assertRaises(R.ArchiveRefused):R.persist_mime(q,'EML-0001',mime('changed'))
    def test_accepted_vs_unknown_evidence(self):
        import json
        mail=dict(id='EML-0001',status='delivery_unconfirmed',smtp_status='accepted',
            delivery_status='smtp_accepted_archive_unverified',sent_at=None,smtp_message_id=None,crm_event_id=None,
            email_mcp_msgid=MID,ai_metadata_json='{}',approved_content_hash='abc',content_hash='abc',
            mailbox_account_id='mail_test',transport_job_account_id='mail_test',sales_owner_user_id='usr_test',
            to_addr='buyer@example.invalid',cc='',subject='test',body_text='body',body_html='',in_reply_to='',
            references_json='[]',attachments_json='[]')
        job=dict(external_id=mail['id'],status='sent',smtp_status='accepted',error='sent_archive_unverified',
            sent_at='2026-11-24 16:00:00',request_hash='abc',msgid=MID,smtp_message_id=MID,
            mailbox_account_id='mail_test',owner_user_id='usr_test',attempt_count=1,
            sender='test@example.invalid',to_addr=mail['to_addr'],cc='',subject='test',body='body',html='',
            in_reply_to='',references_json='[]',attachments='[]',
            payload_json=json.dumps({'payload':dict(approved=True,request_hash='abc',expected_sender='test@example.invalid',external_id=mail['id'])}))
        with patch('email_outbox_service.approval_valid',return_value=True):
            self.assertEqual(R.prepare(mail,job),{})
            for bad in (dict(job,smtp_status='delivery_unknown',status='delivery_unknown'),dict(job,attempt_count=2),dict(job,body='changed'),dict(job,owner_user_id='other')):
                with self.assertRaises(R.ArchiveRefused):R.prepare(mail,bad)
    def test_traversal_rejected(self):
        with self.assertRaises(R.ArchiveRefused):R.spool_path(Path('/tmp/queue'),'../x')

if __name__=='__main__':unittest.main()
