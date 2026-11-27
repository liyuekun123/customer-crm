"""Synthetic retained quote/sample commercial gate regression, no external actions."""
import os
import tempfile
import unittest

import db
import opportunity_service as OPS
import opportunity_task_service as OTS
import task_work_service as TWS

class RetainedCommercialGateTests(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix="retained-commercial-gate-",suffix=".db")
        os.close(fd);os.unlink(self.path)
        self.conn=db.get_conn(self.path)
        db.init_db(self.conn)
        self.conn.execute(
            """INSERT INTO customers(id,name,status,source_primary,profile_md,
               created_at,updated_at)
               VALUES('CUS-DEMO','Demo Polymer Trading','已回复','Email Inquiry',
                      '【新询盘自动初步背调 v1】尚缺主体核实',
                      '2026-10-27','2026-10-27')""")
        self.opp=OPS.create_opportunity(
            self.conn,"CUS-DEMO",stage="quote_sample",
            title="Historical quote / sample inquiry",actor="test")
        self.conn.execute(
            """INSERT INTO quotes(id,customer_id,opportunity_id,product_code,price,currency,
               created_at) VALUES('Q-DEMO','CUS-DEMO',?,'AO-168',1800,'USD','2026-10-20')""",
            (self.opp["id"],))
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):os.unlink(self.path)

    def _insert_research(self):
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,task_type,action,status,
               processing_state,kind,priority,due_date,created_at,updated_at,is_send)
               VALUES('TSK-COUNTRY','CUS-DEMO','lanjing_existing_country_research',
                 'Verify country','open','research_due','action','A',
                 '2026-10-27 09:00:00','now','now',0)""")
        self.conn.commit()

    def _insert_real_smtp_accepted_quote(self, *, delivery_status="smtp_accepted_all"):
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,email,is_do_not_send)
               VALUES('CON-BUYER','CUS-DEMO','Buyer','buyer@example.invalid',0)""")
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,
                       occurred_at_bj,subject)
               VALUES('EVT-QUOTED','CUS-DEMO','email','out','报价',
                      '2026-10-21 18:08:25','Synthetic quote')""")
        self.conn.execute(
            "UPDATE quotes SET event_id='EVT-QUOTED' WHERE id='Q-DEMO'")
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,contact_id,crm_event_id,
                to_addr,subject,status,approval_status,sent_at,smtp_status,
                delivery_status,created_at,updated_at)
               VALUES('EML-QUOTED','CUS-DEMO','CON-BUYER','EVT-QUOTED',
                      'buyer@example.invalid','Synthetic quote','sent',
                      'approved','2026-10-21 18:08:25','sent',?,
                      '2026-10-21 18:08:25','2026-10-21 18:08:25')""",
            (delivery_status,))
        self.conn.commit()

    def test_smtp_accepted_quote_enters_feedback_without_read_receipt_or_identity_gate(self):
        self._insert_research()
        self.conn.execute(
            "UPDATE tasks SET status='done',processing_state='done' WHERE id='TSK-COUNTRY'")
        self.conn.commit()
        self._insert_real_smtp_accepted_quote()
        policy=OPS.next_best_action(self.conn,self.opp["id"])
        self.assertEqual(policy["action"],"follow_quote_sample")
        self.assertFalse(policy["blocked"])
        preview=OTS.preview(self.conn)
        self.assertEqual(preview["items"][0]["status"],"would_create")
        created=OTS.materialize_opportunity(self.conn,self.opp["id"])
        self.assertEqual(created["task_type"],"opportunity_follow_quote_sample")
        self.assertTrue(created["created"])
        again=OTS.materialize_opportunity(self.conn,self.opp["id"])
        self.assertEqual(again["status"],"reused")
        self.assertFalse(again["created"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND status='open'",
            (self.opp["id"],)).fetchone()[0],1)
        self.assertEqual(self.conn.execute(
            "SELECT is_send,requires_approval FROM tasks WHERE id=?",
            (created["task_id"],)).fetchone()[:],(1,1))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND task_type='opportunity_commercial_identity_gate'",
            (self.opp["id"],)).fetchone()[0],0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_rejected_or_bounced_quote_does_not_unlock_followup(self):
        self._insert_real_smtp_accepted_quote(delivery_status="partial_smtp_refusal")
        denied=OPS.next_best_action(self.conn,self.opp["id"])
        self.assertEqual(denied["action"],"explicit_next_action")
        self.assertIn("退信",denied["label"])
        self.conn.execute(
            "UPDATE email_outbox SET delivery_status='smtp_accepted_all',last_bounce_at='2026-10-22 12:00' WHERE id='EML-QUOTED'")
        self.conn.commit()
        denied=OPS.next_best_action(self.conn,self.opp["id"])
        self.assertEqual(denied["action"],"explicit_next_action")

    def test_sent_without_optional_transport_fields_still_counts_for_feedback(self):
        self._insert_real_smtp_accepted_quote()
        self.conn.execute(
            "UPDATE email_outbox SET smtp_status=NULL,delivery_status=NULL WHERE id='EML-QUOTED'")
        self.conn.commit()
        result=OPS.next_best_action(self.conn,self.opp["id"])
        self.assertEqual(result["action"],"follow_quote_sample")
        self.assertFalse(result["blocked"])

    def test_internal_research_does_not_force_identity_manual_gate(self):
        self._insert_research()
        p=OTS.preview(self.conn)
        self.assertEqual(p["items"][0]["status"],"would_create")
        response=OTS.materialize_opportunity(self.conn,self.opp["id"])
        self.assertEqual(response["task_type"],"opportunity_explicit_action")
        self.assertTrue(response["created"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND task_type='opportunity_commercial_identity_gate'",
            (self.opp["id"],)).fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_finished_research_never_creates_identity_gate(self):
        self._insert_research()
        self.conn.execute("UPDATE tasks SET status='done',processing_state='done' WHERE id='TSK-COUNTRY'")
        self.conn.commit()
        p=OTS.preview(self.conn)
        self.assertEqual(p["would_create"],1)
        result=OTS.materialize_opportunity(self.conn,self.opp["id"])
        self.assertEqual(result["status"],"created")
        task=self.conn.execute("SELECT * FROM tasks WHERE id=?",(result["task_id"],)).fetchone()
        self.assertEqual(task["task_type"],"opportunity_explicit_action")
        self.assertEqual(task["is_send"],0)
        second=OTS.materialize_opportunity(self.conn,self.opp["id"])
        self.assertFalse(second["created"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE customer_id=? AND task_type=?",
            ("CUS-DEMO","opportunity_commercial_identity_gate")).fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM opportunity_samples").fetchone()[0],0)
        self.assertEqual(self.conn.execute("PRAGMA quick_check").fetchone()[0],"ok")

    def test_exhausted_research_does_not_escalate_identity_manually(self):
        self._insert_research()
        self.conn.execute(
            "UPDATE tasks SET attempt_index=3,processing_state='research_retry' "
            "WHERE id='TSK-COUNTRY'")
        self.conn.commit()
        preview=OTS.preview(self.conn)
        self.assertEqual(preview["would_create"],1)
        result=OTS.materialize_opportunity(self.conn,self.opp["id"])
        self.assertEqual(result["status"],"created")
        row=self.conn.execute(
            "SELECT task_type,is_send,processing_state FROM tasks WHERE id=?",
            (result["task_id"],)).fetchone()
        self.assertEqual(tuple(row),("opportunity_explicit_action",0,"idle"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_no_genuine_commercial_evidence_requests_internal_quote_review(self):
        self.conn.execute("DELETE FROM quotes WHERE opportunity_id=?",(self.opp["id"],))
        self.conn.commit()
        result=OTS.materialize_opportunity(self.conn,self.opp["id"])
        self.assertEqual(result["status"],"created")
        self.assertEqual(result["task_type"],"opportunity_explicit_action")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND task_type='opportunity_commercial_identity_gate'",
            (self.opp["id"],)).fetchone()[0],0)

    def test_real_inbound_without_quote_goes_to_quote_preparation_not_identity_gate(self):
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,occurred_at_bj)
               VALUES('EVT-INQ','CUS-DEMO','email','in','客户回复','2026-10-20 11:30:00')"""
        )
        self.conn.commit()
        decision=OPS.next_best_action(self.conn,self.opp["id"])
        self.assertEqual(decision["action"],"prepare_quote_sample")
        result=OTS.materialize_opportunity(self.conn,self.opp["id"])
        self.assertEqual(result["task_type"],"opportunity_prepare_quote_sample")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_obsolete_machine_identity_gate_retired_without_touching_quote_draft(self):
        self._insert_real_smtp_accepted_quote()
        opp=OPS.get_opportunity(self.conn,self.opp["id"])
        old_note=OTS._task_note(opp,{"action":"verify_commercial_identity"},
                                "verify_commercial_identity")
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,opportunity_id,task_type,
               status,kind,action,processing_state,worker_state,
               note,created_at,updated_at,is_send)
               VALUES('TSK-LEGACY','CUS-DEMO',?,'opportunity_commercial_identity_gate',
                      'open','action','旧的身份核验','needs_human','needs_human',?,
                      '2026-10-22','2026-10-22',0)""",
            (self.opp["id"],old_note))
        self.conn.commit()
        result=OTS.materialize_opportunity(self.conn,self.opp["id"])
        self.assertEqual(result["task_type"],"opportunity_follow_quote_sample")
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id='TSK-LEGACY'").fetchone()[0],
            "cancelled")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

if __name__=="__main__":unittest.main()
