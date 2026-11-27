"""Fictional-only proof that legacy pending mail moves to scoped approval."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import email_outbox_service as EOS
import multi_sales_step6_legacy_migration as M
import multi_sales_step5_writer_stop as STOP


class Step6PendingMigrationTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(prefix='step6-only-fake-')
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.db=self.root/'crm.db'
        self.old=self.root/'outbox.db'
        self.ids=('EML-0366','EML-0367')
        with sqlite3.connect(self.db) as c:
            c.executescript('''CREATE TABLE email_outbox(
              id TEXT PRIMARY KEY,customer_id TEXT,
              reply_to_inbound_id TEXT, to_addr TEXT,cc TEXT,subject TEXT,
              body_text TEXT,body_html TEXT,attachments_json TEXT,
              send_at_beijing TEXT,in_reply_to TEXT,references_json TEXT,
              mailbox_account_id TEXT,sales_owner_user_id TEXT,
              sender_identity_hash TEXT,signature_snapshot_hash TEXT,
              status TEXT,approval_status TEXT,approved_by TEXT,
              approved_at TEXT,approved_by_user_id TEXT,
              smtp_message_id TEXT,sent_at TEXT,review_held_at TEXT,
              content_hash TEXT,approved_content_hash TEXT,
              email_mcp_msgid TEXT,needs_attention INTEGER,
              ai_metadata_json TEXT,updated_at TEXT,scheduled_at TEXT);''')
            self.original={}
            for i,eid in enumerate(self.ids):
                row={'id':eid,'customer_id':'CUS-fake','reply_to_inbound_id':None,
                    'to_addr':'buyer@example.test','cc':'','subject':f'Test {i}',
                    'body_text':'Hello synthetic test','body_html':'',
                    'attachments_json':'[]','send_at_beijing':
                    ('2026-11-09 14:00' if i else '2026-11-09 22:00'),
                    'in_reply_to':None,'references_json':'[]',
                    'mailbox_account_id':None,'sales_owner_user_id':None,
                    'sender_identity_hash':None,'signature_snapshot_hash':None,
                    'status':'scheduled','approval_status':'approved',
                    'approved_by':'user','approved_at':'2026-11-07 10:40:00',
                    'approved_by_user_id':None,'smtp_message_id':None,
                    'sent_at':None,'review_held_at':None,
                    'email_mcp_msgid':f'original-{i}','needs_attention':0,
                    'ai_metadata_json':'{}','updated_at':'2026-11-07 10:44:00',
                    'scheduled_at':'2026-11-07 10:44:00'}
                h=EOS.compute_content_hash(row)
                row.update({'content_hash':h,'approved_content_hash':h})
                self.original[eid]=row
                cols=','.join(row)
                c.execute(f'INSERT INTO email_outbox({cols}) VALUES ('+
                          ','.join('?'*len(row))+')',tuple(row.values()))
        with sqlite3.connect(self.old) as c:
            c.executescript('''CREATE TABLE outbox(
               external_id TEXT PRIMARY KEY,msgid TEXT,request_hash TEXT,
               mode TEXT,status TEXT,smtp_status TEXT,smtp_message_id TEXT,
               sent_at TEXT,last_attempt_at TEXT,retry_count INTEGER,
               send_at_cst TEXT,to_addr TEXT,cc TEXT,subject TEXT,body TEXT,
               html TEXT,in_reply_to TEXT,attachments TEXT,
               references_json TEXT,error TEXT,next_attempt_at TEXT);''')
            for eid,row in self.original.items():
                c.execute('''INSERT INTO outbox VALUES
                  (?,?,?,'scheduled','pending',NULL,NULL,NULL,NULL,0,
                   ?,?,?,?,?,?,?,?,'[]',NULL,NULL)''',
                   (eid,row['email_mcp_msgid'],row['content_hash'],
                    row['send_at_beijing'],row['to_addr'],row['cc'],
                    row['subject'],row['body_text'],row['body_html'],
                    row['in_reply_to'],row['attachments_json']))

    def test_readonly_plan_has_two_exact_approvals(self):
        plan=M.plan(self.db,self.old,now=datetime(2026,11,7,21,0,
                                                  tzinfo=ZoneInfo('Asia/Shanghai')))
        self.assertEqual({p['email_id'] for p in plan},set(self.ids))
        with sqlite3.connect(self.old) as c:
            self.assertEqual(c.execute(
                "SELECT count(*) FROM outbox WHERE status='pending'"
                ).fetchone()[0],2)

    def test_hash_mismatch_denies_migration_and_preserves_sources(self):
        with sqlite3.connect(self.old) as c:
            c.execute("UPDATE outbox SET request_hash='bad' WHERE external_id=?",
                      (self.ids[0],))
        with self.assertRaisesRegex(M.MigrationDenied,'hash'):
            M.plan(self.db,self.old)
        with sqlite3.connect(self.db) as c:
            self.assertEqual(c.execute(
                "SELECT count(*) FROM email_outbox WHERE status='scheduled'"
                ).fetchone()[0],2)

    def test_no_host_stop_never_mutates_sources(self):
        with patch.object(STOP,'host_stop_verified',return_value=False):
            with self.assertRaisesRegex(M.MigrationDenied,'disabled'):
                M.transfer(self.db,self.old,operator_authorized=True,
                           backup_verified=True)

    def test_complete_fake_retirement_requires_fresh_owner_approval(self):
        with patch.object(STOP,'host_stop_verified',return_value=True),\
             patch.dict(os.environ,{'CRM_TEST_MODE':'0'}):
            result=M.transfer(self.db,self.old,operator_authorized=True,
                              backup_verified=True)
        self.assertEqual(result['migrated'],2)
        self.assertTrue(result['new_4193_personal_approval_required'])
        with sqlite3.connect(self.old) as c:
            self.assertEqual(c.execute(
                "SELECT count(*) FROM outbox WHERE status='cancelled'"
                ).fetchone()[0],2)
        with sqlite3.connect(self.db) as c:
            c.row_factory=sqlite3.Row
            for r in c.execute('SELECT * FROM email_outbox'):
                row=dict(r)
                self.assertEqual(row['status'],'awaiting_approval')
                self.assertEqual(row['approval_status'],'awaiting_approval')
                self.assertEqual(row['sales_owner_user_id'],'usr_alex')
                self.assertEqual(row['mailbox_account_id'],'mail_alex_lanjing')
                self.assertIsNone(row['email_mcp_msgid'])
                self.assertIsNone(row['approved_content_hash'])
                self.assertEqual(row['send_at_beijing'],
                                 self.original[row['id']]['send_at_beijing'])
                self.assertEqual(row['content_hash'],EOS.compute_content_hash(row))
                metadata=json.loads(row['ai_metadata_json'])['step6_migrated_legacy']
                self.assertEqual(metadata['approved_content_hash'],
                                 self.original[row['id']]['content_hash'])


if __name__=='__main__':unittest.main()
