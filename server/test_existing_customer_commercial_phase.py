"""Phase P0 regression tests: existing-customer opportunity and commercial truth.
All fixtures live in a fresh temporary SQLite database; never touch real clients.
"""
import os
import tempfile
import unittest

import db
import opportunity_service as OPS
import opportunity_task_service as OTS


class ExistingCustomerCommercialPhaseTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="crm-commercial-phase-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,country,profile_md,created_at,updated_at)
               VALUES('CUS-P0','Synthetic Existing Account','跟进中','India','verified profile',?,?)""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,email,is_primary,verify_result)
               VALUES('CON-P0','CUS-P0','Purchaser','Buyer','test@example.invalid',1,'通过')"""
        )
        self.conn.execute("INSERT INTO products(code,name,category,source) VALUES('AO-1010','Synthetic 1010','ANTIOXIDANTS','test')")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def opp(self, stage):
        return OPS.create_opportunity(self.conn, 'CUS-P0', title='Synthetic AO-1010 inquiry',
                                      stage=stage, actor='test')

    def test_superseded_idle_legacy_research_does_not_block_commercial_stage(self):
        opp = self.opp('quote_sample')
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,opportunity_id,task_type,trigger_type,
                         action,due_date,status,note,created_at,updated_at)
               VALUES('T-LEGACY','CUS-P0',?,'opportunity_research_company',
                      'opportunity_next_action','old company research',?,'open',?,?,?)""",
            (opp['id'], now, '【V3 Opportunity Task v1】\nlegacy action not structured', now, now),
        )
        out = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        self.assertTrue(out['created'])
        self.assertEqual(out['task_type'], 'opportunity_explicit_action')
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id='T-LEGACY'").fetchone()['status'], 'cancelled')
        self.assertEqual(OTS.materialize_opportunity(self.conn,opp['id'])['status'],'reused')
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND status='open'",
            (opp['id'],)).fetchone()[0], 1)

    def test_human_identity_hold_not_retired(self):
        opp = self.opp('quote_sample')
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,opportunity_id,task_type,trigger_type,
                           action,due_date,status,processing_state,worker_state,
                           note,created_at,updated_at)
               VALUES('T-HOLD','CUS-P0',?,'opportunity_research_company',
                      'opportunity_next_action','needs identity check',?,'open',
                      'needs_human','needs_human',?,?,?)""",
            (opp['id'],now,'【V3 Opportunity Task v1】\nidentity hold',now,now),
        )
        result=OTS.materialize_opportunity(self.conn,opp['id'],actor='test')
        self.assertEqual(result['status'],'existing_task')
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id='T-HOLD'").fetchone()['status'],'open')

    def test_sent_quote_missing_or_expired_validity_does_not_block_feedback(self):
        opp = self.opp('quote_sample')
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,occurred_at_bj,created_at)
               VALUES('E-QUOTE','CUS-P0','email','out','报价','2026-10-20 10:00:00',?)""", (now,))
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,to_addr,subject,body_text,status,
                       approval_status,crm_event_id,sent_at,created_at,updated_at)
               VALUES('M-QUOTE','CUS-P0','test@example.invalid','Quotation','Test',
                      'sent','approved','E-QUOTE','2026-10-20 10:00:00',?,?)""",
            (now,now))
        self.conn.execute(
            """INSERT INTO quotes(id,customer_id,event_id,opportunity_id,product_code,
                       price,currency,valid_until,created_at)
               VALUES('Q-P0','CUS-P0','E-QUOTE',?,'AO-1010',2.0,'USD',NULL,?)""",
            (opp['id'],now))
        self.assertEqual(OPS.next_best_action(self.conn,opp['id'])['action'],'follow_quote_sample')
        first=OTS.materialize_opportunity(self.conn,opp['id'])
        self.assertEqual(first['task_type'],'opportunity_follow_quote_sample')
        self.conn.execute("UPDATE quotes SET valid_until='2020-01-01' WHERE id='Q-P0'")
        expired=OPS.next_best_action(self.conn,opp['id'],exclude_task_id=first['task_id'])
        self.assertEqual(expired['action'],'follow_quote_sample')
        self.assertEqual(expired['quote_terms_status'],'expired')
        self.conn.execute("UPDATE quotes SET valid_until='2099-01-01' WHERE id='Q-P0'")
        self.assertEqual(OPS.next_best_action(self.conn,opp['id'],exclude_task_id=first['task_id'])['action'],'follow_quote_sample')
        follow=OTS.materialize_opportunity(self.conn,opp['id'])
        self.assertEqual(follow['status'],'reused')
        self.assertEqual(follow['task_id'],first['task_id'])
        self.assertEqual(OTS.materialize_opportunity(self.conn,opp['id'])['status'],'reused')
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_trial_without_delivery_is_internal_until_delivery_recorded(self):
        opp=self.opp('trial')
        first=OTS.materialize_opportunity(self.conn,opp['id'])
        self.assertEqual(first['task_type'],'opportunity_explicit_action')
        self.assertEqual(first['created'],True)
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO opportunity_samples(id,opportunity_id,customer_id,product_code,
                         status,shipped_at,delivered_at,feedback_due_at,created_at,updated_at)
               VALUES('S-P0',?,'CUS-P0','AO-1010','delivered',
                      '2026-10-19 10:00:00','2026-10-20 10:00:00',
                      '2026-10-27 10:00:00',?,?)""", (opp['id'],now,now))
        next_task=OTS.materialize_opportunity(self.conn,opp['id'])
        self.assertEqual(next_task['task_type'],'opportunity_trial_feedback')
        row=self.conn.execute(
            "SELECT due_date,is_send,requires_approval FROM tasks WHERE id=?",
            (next_task['task_id'],)).fetchone()
        self.assertEqual(row['due_date'],'2026-10-27 10:00:00')
        self.assertEqual((row['is_send'],row['requires_approval']),(1,1))
        self.assertEqual(OTS.materialize_opportunity(self.conn,opp['id'])['status'],'reused')
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)


    def test_duplicate_materialized_tasks_keep_inflight_approval(self):
        opp=self.opp('engaged')
        now=db.now_str()
        for tid in ('T-STALER','T-APPROVED'):
            self.conn.execute(
                """INSERT INTO tasks(id,customer_id,opportunity_id,task_type,trigger_type,
                                     status,note,action,created_at,updated_at)
                   VALUES(?,'CUS-P0',?,'opportunity_clarify_need','opportunity_next_action',
                          'open',?,'clarify need',?,?)""",
                (tid,opp['id'],
                 '【V3 Opportunity Task v1】\nmaterialized_action=clarify_need\nopportunity_stage=engaged',
                 now,now))
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,task_id,to_addr,subject,body_text,
                        status,approval_status,created_at,updated_at)
               VALUES('M-ACTIVE','CUS-P0','T-APPROVED','test@example.invalid','Test',
                      'Safe test','awaiting_approval','awaiting_approval',?,?)""",
            (now,now))
        out=OTS.materialize_opportunity(self.conn,opp['id'])
        self.assertEqual(out['status'],'in_flight_outbox')
        self.assertEqual(out['task_id'],'T-APPROVED')
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id='T-STALER'").fetchone()['status'],'cancelled')
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id='T-APPROVED'").fetchone()['status'],'open')
        self.assertEqual(self.conn.execute(
            "SELECT status FROM email_outbox WHERE id='M-ACTIVE'").fetchone()['status'],'awaiting_approval')

    def test_closed_opportunity_never_silently_retires_inflight_approval(self):
        opp=self.opp('engaged')
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,opportunity_id,task_type,trigger_type,
                                     status,note,action,created_at,updated_at)
               VALUES('T-CLOSE','CUS-P0',?,'opportunity_clarify_need','opportunity_next_action',
                      'open',?,'clarify need',?,?)""",
            (opp['id'],
             '【V3 Opportunity Task v1】\nmaterialized_action=clarify_need\nopportunity_stage=engaged',
             now,now))
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,task_id,to_addr,subject,body_text,
                        status,approval_status,created_at,updated_at)
               VALUES('M-CLOSE','CUS-P0','T-CLOSE','test@example.invalid','Test',
                      'Safe test','scheduled','approved',?,?)""",(now,now))
        OPS.update_opportunity(self.conn,opp['id'],
                               {'stage':'lost','closed_reason':'synthetic test close'},actor='test')
        out=OTS.materialize_opportunity(self.conn,opp['id'])
        self.assertEqual(out['status'],'closed_protected_requires_review')
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id='T-CLOSE'").fetchone()['status'],'open')
        self.assertEqual(self.conn.execute(
            "SELECT status FROM email_outbox WHERE id='M-CLOSE'").fetchone()['status'],'scheduled')

if __name__ == '__main__':
    unittest.main()
