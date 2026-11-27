"""Official-contact approval lane integrity: synthetic customers only."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import lanjing_verified_research_outreach_service as S

class OfficialDraftIntegrityTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.conn=db.get_conn(str(Path(temp.name)/"test.db"))
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.conn.execute("CREATE TABLE IF NOT EXISTS lanjing_history_links "
            "(lanjing_customer_id TEXT PRIMARY KEY,legacy_customer_id TEXT NOT NULL)")
        self.conn.execute(
            "INSERT INTO customers(id,name,domain,country,status,excluded,"
            "created_at,updated_at) VALUES('CUS-X','Example Polymer Buyer',"
            "'example.test','Germany','待开发',0,'now','now')")
        self.conn.execute("INSERT INTO lanjing_history_links VALUES('CUS-X','CUS-OLD')")
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,email,source,verify_result,"
            "email_mx,is_do_not_send,verified_at) VALUES('CON-X','CUS-X',"
            "'info@example.test','Agent官网研究:https://example.test/contact',"
            "'通过',1,0,'2026-10-27 09:00:00')")
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,task_type,status,processing_state,
            action,kind,priority,due_date,created_at,updated_at,requires_approval)
            VALUES('TSK-X','CUS-X','lanjing_existing_product_application_research',
            'open','research_due','Check grades','action','B',
            '2000-01-01 00:00:00','now','now',0)""")
        self.conn.commit()

    def _eligible(self,restriction=None):
        contact=dict(self.conn.execute("SELECT * FROM contacts WHERE id='CON-X'").fetchone())
        customer=dict(self.conn.execute("SELECT * FROM customers WHERE id='CUS-X'").fetchone())
        with patch.object(S.POOL,"_historical_research_allowed",return_value=True),\
             patch.object(S.FIRST,"_facts",return_value=(customer,{"evidence":[]})),\
             patch.object(S.FIRST,"_restriction_errors",return_value=restriction or []),\
             patch.object(S.POOL,"_rank",return_value=65):
            return S._customer_eligible(self.conn,contact,customer,'CUS-OLD')

    def test_product_research_does_not_block_verified_site_contact(self):
        self.assertTrue(self._eligible())
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_identity_research_and_suppression_still_block(self):
        self.conn.execute(
          "UPDATE tasks SET task_type='lanjing_existing_entity_check' WHERE id='TSK-X'")
        self.conn.commit()
        self.assertFalse(self._eligible())
        self.conn.execute(
          "UPDATE tasks SET task_type='lanjing_existing_product_application_research'"
          " WHERE id='TSK-X'")
        self.conn.commit()
        self.assertFalse(self._eligible(['historical_hard_stop']))

    def _insert_orphan(self,taskid):
        self.conn.execute(
          """INSERT INTO tasks(id,customer_id,task_type,status,processing_state,
            action,kind,priority,due_date,created_at,updated_at,requires_approval)
          VALUES(?,'CUS-X','first_touch','open','awaiting_email_approval',
          '审核官网新客户首封开发邮件','waiting','B','2000-01-01 00:00:00',
          '2000-01-01 00:00:00','now',1)""",(taskid,))
        self.conn.execute(
          "UPDATE tasks SET note='官网正式联系人独立 MX 已通过；人工审批' WHERE id=?",
          (taskid,))
        self.conn.commit()

    def test_missing_mail_is_not_a_real_approval_and_retries_once(self):
        self._insert_orphan('TSK-BAD-1')
        self.assertEqual(S.reconcile_missing_review_drafts(self.conn)['count'],1)
        self.assertEqual(self.conn.execute(
           "SELECT status FROM tasks WHERE id='TSK-BAD-1'").fetchone()[0],'open')
        r=S.reconcile_missing_review_drafts(self.conn,apply=True)
        self.assertEqual(r['items'][0]['status'],'safe_retry')
        self.assertEqual(self.conn.execute(
           "SELECT status,processing_state FROM tasks WHERE id='TSK-BAD-1'"
        ).fetchone()[:],('cancelled','orphaned_draft_missing'))
        self.assertEqual(S.reconcile_missing_review_drafts(self.conn,apply=True)['count'],0)
        self._insert_orphan('TSK-BAD-2')
        r=S.reconcile_missing_review_drafts(self.conn,apply=True)
        self.assertEqual(r['items'][0]['status'],'human_review')
        self.assertEqual(self.conn.execute(
           "SELECT status,processing_state FROM tasks WHERE id='TSK-BAD-2'"
        ).fetchone()[:],('open','needs_human'))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT is_do_not_send FROM contacts WHERE id='CON-X'").fetchone()[0],0)

if __name__=='__main__':
    unittest.main()
