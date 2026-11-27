"""Synthetic completed-receipt replay. No Provider, customer, or send."""
import sqlite3
import unittest
from unittest.mock import Mock
import db
import lanjing_d15_completed_receipt_reconcile as REC


class CompletedD15ReceiptRecovery(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(':memory:')
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        # Production's Provider audit receipt columns are added by the
        # Provider service migration; base test db.init_db intentionally
        # does not yet include them.
        self.conn.execute('ALTER TABLE provider_call_audit ADD COLUMN receipt_source TEXT')
        self.conn.execute('ALTER TABLE provider_call_audit ADD COLUMN receipt_id TEXT')
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO customers(id,name,status,excluded) "
            "VALUES('CUS-SYN','Synthetic Polymer','已发邮件',0)")
        self.conn.execute("""INSERT INTO tasks(id,customer_id,status,task_type,
          processing_state,is_send,kind,due_date,next_worker_at,note)
          VALUES('TSK-SYN','CUS-SYN','open','no_reply_followup','idle',1,
           'follow_up','2026-11-24 09:00','2026-11-25 13:33',
           '【跟进Provider自动重试】第1次；【跟进Provider自动重试】第2次')""")
        self.conn.execute("""INSERT INTO email_outbox(id,customer_id,to_addr,
          subject,status,approval_status,sent_at,smtp_message_id)
          VALUES('EML-SENT','CUS-SYN','buyer@synthetic.example','Offer',
           'sent','approved','2026-11-16 09:00:00','<synthetic-parent>')""")
        self.conn.execute("""INSERT INTO email_followup_generation(
           id,task_id,customer_id,provider,prompt_version,input_hash,
           status,error,anchor_at,outbox_id)
          VALUES('FUP-SYN','TSK-SYN','CUS-SYN','codex','synthetic-v3',
           'synthetic-hash','failed','Provider did not return draft body',
           '2026-11-16 09:01:00',NULL)""")
        for index in range(2):
            self.conn.execute("""INSERT INTO provider_call_audit(
              id,task_name,prompt_version,provider_mode,skill_routing_version,
              crm_task_id,customer_id,status,receipt_id,started_at)
              VALUES(?,?,?,?,?,?,?,?,?,?)""",
              (f'PCA-SYN-{index}','generate_customer_followup_v1',
               'synthetic-v3','codex','none','TSK-SYN','CUS-SYN','completed',f'{index:020x}',
               f'2026-11-24 10:0{index}:00'))
        self.conn.commit()
        self.receipt=Mock(side_effect=lambda rid:dict(
            followup_decision='research_first',
            decision_reason='Repeated referrals need buyer contact research',
            suggested_body='',suggested_subject='Re: Synthetic supply'))

    def test_read_only_preview_then_research_only_one_time(self):
        before=self.conn.total_changes
        preview=REC.reconcile(self.conn,apply=False,receipt_fn=self.receipt)
        self.assertEqual(len(preview['eligible']),1)
        self.assertEqual(self.conn.total_changes,before)
        change=REC.reconcile(self.conn,apply=True,receipt_fn=self.receipt)
        self.assertEqual(change['corrected'],['TSK-SYN'])
        self.assertEqual(change['provider_calls'],0)
        self.assertEqual(self.conn.execute("SELECT task_type FROM tasks WHERE id='TSK-SYN'").fetchone()[0],
                         'contact_research')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],1)
        self.assertEqual(self.conn.execute("SELECT status FROM email_outbox WHERE id='EML-SENT'").fetchone()[0],
                         'sent')
        self.assertEqual(REC.reconcile(self.conn,apply=True,
                                       receipt_fn=self.receipt)['corrected'],[])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM change_log WHERE field=?",
                         (REC.VERSION,)).fetchone()[0],1)
        # A historic false-error human hold cannot keep a recovered research
        # task permanently stuck; releasing that hold is one-time and still
        # does not create a customer email or a Provider call.
        self.conn.execute("UPDATE tasks SET processing_state='needs_human',worker_state='pending' "
                          "WHERE id='TSK-SYN'")
        hold=REC.reconcile(self.conn,apply=True,receipt_fn=self.receipt)
        self.assertEqual(hold['obsolete_holds_released'],['TSK-SYN'])
        self.assertEqual(self.conn.execute('SELECT processing_state FROM tasks WHERE id=?',
                           ('TSK-SYN',)).fetchone()[0],'idle')
        self.assertEqual(REC.reconcile(self.conn,apply=True,
                          receipt_fn=self.receipt)['obsolete_holds_released'],[])

    def test_no_buyer_research_without_completed_model_decision(self):
        bad=Mock(return_value={'followup_decision':'send_candidate',
                               'suggested_body':'','decision_reason':''})
        self.assertEqual(REC.reconcile(self.conn,apply=True,receipt_fn=bad)['corrected'],[])
        self.assertEqual(self.conn.execute("SELECT task_type FROM tasks WHERE id='TSK-SYN'").fetchone()[0],
                         'no_reply_followup')

    def test_new_inbound_or_live_scheduled_draft_protects_original(self):
        self.conn.execute("""INSERT INTO email_inbound(
              id,customer_id,received_at_bj,imap_folder,imap_uidvalidity,
              imap_uid,references_json,to_json,cc_json,body_truncated,
              attachments_json,kind,match_status)
              VALUES('INB-SYN','CUS-SYN','2026-11-20 12:00:00',
              'INBOX','77','108','[]','[]','[]',0,'[]','customer_reply','matched')""")
        self.assertEqual(REC.reconcile(self.conn,apply=True,
                                       receipt_fn=self.receipt)['corrected'],[])
        self.conn.execute("DELETE FROM email_inbound WHERE id='INB-SYN'")
        self.conn.execute("""INSERT INTO email_outbox(id,customer_id,task_id,status,
            approval_status) VALUES('EML-NEW','CUS-SYN','TSK-SYN',
                                   'scheduled','approved')""")
        self.assertEqual(REC.reconcile(self.conn,apply=True,
                                       receipt_fn=self.receipt)['corrected'],[])

