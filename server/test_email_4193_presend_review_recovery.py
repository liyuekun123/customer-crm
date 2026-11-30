"""Synthetic operator recovery tests, no network and no live CRM writes."""
import unittest
from unittest.mock import patch
import email_4193_presend_review_recovery as R
import email_outbox_service as EOS
from test_multi_sales_personal_4193_terminal_reconciler import SyntheticUnknownResultTests

class RecoveryTests(unittest.TestCase):
    def setUp(self):
        f=SyntheticUnknownResultTests("test_proven_unknown_moves_to_terminal_no_business_sent")
        f.setUp();self.addCleanup(f.doCleanups)
        self.f=f;self.c=f.c
        # Inherited synthetic fixture uses fictional mailbox IDs without registry provisioning.
        self.c.execute("PRAGMA foreign_keys=OFF")
        self.c.execute("INSERT INTO tasks(id,customer_id,status,is_send,processing_state) VALUES('TSK-SYNTH','CUS-SYNTH','open',1,'awaiting_scheduled_send')")
        self.c.execute("UPDATE email_outbox SET task_id='TSK-SYNTH',in_reply_to='<prior@example.test>',references_json='[\"<prior@example.test>\"]' WHERE id=?",(f.id,))
        f.hash=EOS.compute_content_hash(f.read())
        self.c.execute("UPDATE email_outbox SET content_hash=?,approved_content_hash=? WHERE id=?",(f.hash,f.hash,f.id))
        self.c.execute("UPDATE personal_email_handoff_intents SET approved_content_hash=? WHERE email_id=?",(f.hash,f.id))
        self.c.commit()
        for m in (patch.object(R.MAIL,'validate_outbox_account',return_value={}),
                  patch.object(R.BUDGET,'require_slot',return_value={'allowed':True})):
            m.start();self.addCleanup(m.stop)
    def receipt(self,**kw):
        values=dict(smtp_status='preflight_refused',error='presend:smtp_connect',last_attempt_at='2035-01-01 11:00:00')
        values.update(kw)
        return self.f.receipt(**values)
    def test_exact_copy_new_id_original_terminal_and_idempotent(self):
        old=self.f.read()
        result=R.restore(self.c,self.f.id,self.receipt())
        self.c.commit()
        new=dict(self.c.execute("SELECT * FROM email_outbox WHERE id=?",(result['new_id'],)).fetchone())
        for k in ('body_text','body_html','subject','to_addr','cc','attachments_json','task_id','in_reply_to','references_json','sales_owner_user_id','mailbox_account_id'):
            self.assertEqual(new[k],old[k],k)
        self.assertEqual(new['status'],'awaiting_approval')
        for k in ('approved_content_hash','approved_at','email_mcp_msgid','scheduled_at','send_at_beijing','sent_at'):
            self.assertIsNone(new[k],k)
        self.assertEqual(new['content_hash'],EOS.compute_content_hash(new))
        self.assertEqual(self.f.read()['status'],'cancelled')
        self.assertEqual(self.f.read()['smtp_status'],'preflight_refused')
        self.assertEqual(self.c.execute("SELECT processing_state FROM tasks WHERE id='TSK-SYNTH'").fetchone()[0],'awaiting_approval')
        self.assertTrue(R.restore(self.c,self.f.id,self.receipt())['already_exists'])
    def test_unknown_and_wrong_hash_never_copied(self):
        for receipt in (self.receipt(smtp_status='delivery_unknown'),self.receipt(request_hash='wrong')):
            with self.assertRaises(ValueError):R.restore(self.c,self.f.id,receipt)
            self.c.rollback()
        self.assertEqual(self.f.read()['status'],'scheduled')
        self.assertEqual(self.c.execute('SELECT count(*) FROM email_outbox').fetchone()[0],1)
    def test_sent_task_blocks_recovery(self):
        self.c.execute("UPDATE tasks SET status='done' WHERE id='TSK-SYNTH'")
        with self.assertRaises(R.RecoveryRefused):R.restore(self.c,self.f.id,self.receipt())
        self.c.rollback()
    def test_capacity_failure_keeps_original(self):
        with patch.object(R.BUDGET,'require_slot',side_effect=ValueError('capacity')):
            with self.assertRaises(ValueError):R.restore(self.c,self.f.id,self.receipt())
        self.c.rollback()
        self.assertEqual(self.f.read()['status'],'scheduled')
