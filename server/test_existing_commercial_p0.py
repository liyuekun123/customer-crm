"""Regression coverage for evidence-first existing-customer commercial workflows.

Mock SQLite only.  No production customer edits, outbox drafting or network.
"""
import datetime
import os
import tempfile
import unittest

import db
import opportunity_service as OPS
import opportunity_task_service as OTS


class ExistingCommercialP0Tests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="existing-commercial-p0-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,profile_md,country,created_at,updated_at)
               VALUES('CUS-P0','Example Material Buyer','跟进中',NULL,'Testland',?,?)""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,email,is_do_not_send,verify_result)
               VALUES('CON-P0','CUS-P0','Purchasing Team','Procurement',
                      'buyer@example.test',0,'通过')"""
        )
        self.conn.execute(
            """INSERT INTO products(code,name,category,source)
               VALUES('AO-1010','Antioxidant 1010','test','test')"""
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def opp(self, stage="quote_sample"):
        return OPS.create_opportunity(
            self.conn, "CUS-P0", title="AO-1010 request",
            stage=stage, product_codes=["AO-1010"], actor="test",
        )

    def sent_quote(self, opportunity_id, suffix, sent_at, *, status="sent"):
        eid = "EVT-" + suffix
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,
                                  occurred_at_bj,created_at)
               VALUES(?,'CUS-P0','email','out','跟进',?,?)""",
            (eid, sent_at, now),
        )
        self.conn.execute(
            """INSERT INTO quotes(id,customer_id,event_id,opportunity_id,product_code,
                                  product_name,price,currency,unit,created_at)
               VALUES(?,'CUS-P0',?,?,'AO-1010','Antioxidant 1010',
                      2.95,'USD','kg',?)""",
            ("QUO-" + suffix, eid, opportunity_id, sent_at),
        )
        if status:
            self.conn.execute(
                """INSERT INTO email_outbox(id,customer_id,crm_event_id,status,to_addr,
                                            sent_at,created_at,updated_at)
                   VALUES(?,'CUS-P0',?,?,'buyer@example.test',?,?,?)""",
                ("EML-" + suffix, eid, status, sent_at, now, now),
            )
        self.conn.commit()
        return eid

    def test_quote_stage_with_empty_profile_is_internal_not_company_research(self):
        opp = self.opp()
        recommendation = OPS.next_best_action(self.conn, opp["id"])
        self.assertEqual(recommendation["action"], "explicit_next_action")
        first = OTS.materialize_opportunity(self.conn, opp["id"], actor="test")
        self.assertTrue(first["created"])
        row = self.conn.execute("SELECT * FROM tasks WHERE id=?", (first["task_id"],)).fetchone()
        self.assertEqual(row["task_type"], "opportunity_explicit_action")
        self.assertEqual(row["is_send"], 0)
        for _ in range(4):
            again = OTS.materialize_opportunity(self.conn, opp["id"], actor="test")
            self.assertEqual(again["status"], "reused")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=?", (opp["id"],)
        ).fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)

    def test_unconfirmed_quote_does_not_generate_customer_followup(self):
        opp = self.opp()
        self.sent_quote(opp["id"], "UNCONFIRMED", "2026-10-22 12:00:00", status="delivery_unconfirmed")
        rec = OPS.next_best_action(self.conn, opp["id"])
        self.assertEqual(rec["action"], "explicit_next_action")
        self.assertEqual(rec["evidence_key"], "commercial_evidence_missing")
        task = OTS.materialize_opportunity(self.conn, opp["id"], actor="test")
        self.assertTrue(task["created"])
        self.assertEqual(self.conn.execute(
            "SELECT is_send FROM tasks WHERE id=?", (task["task_id"],)
        ).fetchone()[0], 0)

    def test_confirmed_quote_generates_single_approval_gated_followup_with_due(self):
        opp = self.opp()
        self.sent_quote(opp["id"], "A", "2026-10-22 12:00:00")
        rec = OPS.next_best_action(self.conn, opp["id"])
        self.assertEqual(rec["action"], "follow_quote_sample")
        self.assertEqual(rec["due_at"], "2026-10-27 10:00:00")
        self.assertIn("有效期", rec["reason"])
        first = OTS.materialize_opportunity(self.conn, opp["id"], actor="test")
        self.assertTrue(first["created"])
        row = self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (first["task_id"],)
        ).fetchone()
        self.assertEqual(row["task_type"], "opportunity_follow_quote_sample")
        self.assertEqual(row["due_date"], rec["due_at"])
        self.assertEqual(row["requires_approval"], 1)
        self.assertEqual(row["is_send"], 1)
        self.assertIn("commercial_evidence_key=quote:EVT-A", row["note"])
        again = OTS.materialize_opportunity(self.conn, opp["id"], actor="test")
        self.assertEqual(again["status"], "reused")
        self.assertEqual(again["task_id"], first["task_id"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox WHERE status='awaiting_approval'"
        ).fetchone()[0], 0)

    def test_orchestrator_reconcile_does_not_treat_its_own_quote_label_as_human_order(self):
        opp = self.opp()
        self.sent_quote(opp["id"], "BACKGROUND", "2026-10-26 17:40:13")
        # Production calls reconcile(), which first fills a missing commercial
        # deadline. That machine-authored label must not turn the actual quote
        # follow-up into a non-sending 'explicit next action' task.
        result = OTS.reconcile(self.conn, actor="opportunity_task_worker")
        self.assertEqual(result["missing_next_action_dates_repaired"]["filled"], 1)
        tasks = [dict(r) for r in self.conn.execute(
            "SELECT * FROM tasks WHERE opportunity_id=?", (opp["id"],)
        )]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["task_type"], "opportunity_follow_quote_sample")
        self.assertEqual(tasks[0]["requires_approval"], 1)
        self.assertEqual(tasks[0]["is_send"], 1)
        repeat = OTS.reconcile(self.conn, actor="opportunity_task_worker")
        self.assertEqual(repeat["created"], 0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=?", (opp["id"],)
        ).fetchone()[0], 1)

    def test_replaces_old_internal_quote_task_even_with_identical_label_and_due(self):
        # Reproduction of the production WPS sequence: the due reconciler
        # first materialized a non-send task whose action and date are EXACTLY
        # the same as the real follow-quote recommendation.
        import services as SV
        opp = self.opp()
        self.sent_quote(opp["id"], "OLD-INTERNAL", "2026-10-26 17:40:13")
        rec = OPS.next_best_action(self.conn, opp["id"])
        self.assertEqual(rec["action"], "follow_quote_sample")
        self.conn.execute(
            "UPDATE sales_opportunities SET next_action=?,next_action_at=? WHERE id=?",
            (rec["label"],rec["due_at"],opp["id"]),
        )
        SV.log_change(self.conn,"sales_opportunities",opp["id"],
                      "next_action",None,rec["label"],
                      actor="opportunity_task_worker",
                      reason="仅补缺失的商机内部下一动作日期；证据不足先核实，不据此发送或承诺报价/样品")
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,opportunity_id,task_type,kind,
                                 action,status,processing_state,note,due_date,
                                 created_at,updated_at)
               VALUES('TSK-OLD-INTERNAL','CUS-P0',?,'opportunity_explicit_action',
                      'action',?,'open','idle',?,?,?,?)""",
            (opp["id"],rec["label"],
             "【V3 Opportunity Task v1】\nmaterialized_action=explicit_next_action\n"
             f"opportunity_id={opp['id']}\nopportunity_stage=quote_sample\n",
             rec["due_at"],db.now_str(),db.now_str()),
        )
        self.conn.commit()

        replacement = OTS.materialize_opportunity(
            self.conn, opp["id"], actor="opportunity_task_worker")
        self.assertTrue(replacement["created"])
        self.assertNotEqual(replacement["task_id"], "TSK-OLD-INTERNAL")
        self.assertEqual(replacement["task_type"], "opportunity_follow_quote_sample")
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id='TSK-OLD-INTERNAL'"
        ).fetchone()[0], "cancelled")
        self.assertEqual(OTS.materialize_opportunity(
            self.conn, opp["id"], actor="opportunity_task_worker"
        )["status"],"reused")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND status='open'",
            (opp["id"],),
        ).fetchone()[0],1)

    def test_old_machine_generated_validity_plan_reconciles_to_real_quote_followup(self):
        import services as SV
        opp=self.opp()
        self.sent_quote(opp["id"],"OLD-AUTO","2026-10-23 14:13:00")
        old="补齐已发报价有效期，再确定客户跟进"
        due="2026-10-28 10:00:00"
        self.conn.execute(
            "UPDATE sales_opportunities SET next_action=?,next_action_at=? WHERE id=?",
            (old,due,opp["id"]))
        SV.log_change(self.conn,"sales_opportunities",opp["id"],
                      "next_action",None,old,actor="opportunity_task_worker",
                      reason="仅补缺失的商机内部下一动作日期；证据不足先核实")
        SV.log_change(self.conn,"sales_opportunities",opp["id"],
                      "next_action_at",None,due,actor="opportunity_task_worker",
                      reason="仅补缺失的商机内部下一动作日期")
        # Simulate an old pre-existing idle internal checkpoint.
        self.conn.execute("""INSERT INTO tasks(
           id,customer_id,opportunity_id,task_type,kind,action,status,
           processing_state,due_date,is_send,requires_approval,note,
           created_at,updated_at) VALUES(
           'TSK-OLD-TERMS','CUS-P0',?,'opportunity_explicit_action',
           'action',?,'open','idle',?,0,0,?,
           '2026-10-27','2026-10-27')""",
           (opp["id"],old,due,
            "【V3 Opportunity Task v1】\nmaterialized_action=explicit_next_action\n"
            f"opportunity_id={opp['id']}\nopportunity_stage=quote_sample\n"
            "commercial_evidence_key="))
        self.conn.commit()
        rec=OPS.next_best_action(self.conn,opp["id"],
                                exclude_task_id="TSK-OLD-TERMS")
        self.assertEqual(rec["action"],"follow_quote_sample")
        self.assertEqual(rec["quote_terms_status"],"unspecified")
        self.assertEqual(rec["due_at"],due)
        outcome=OTS.reconcile(self.conn,limit=50)
        self.assertEqual(outcome["stale_quote_validity_plans_repaired"]["repaired"],1)
        current=OPS.get_opportunity(self.conn,opp["id"])
        self.assertEqual(current["next_action"],"跟进已真实发送报价的客户反馈")
        self.assertEqual(current["next_action_at"],due)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id='TSK-OLD-TERMS'"
        ).fetchone()[0],"cancelled")
        follow=self.conn.execute(
            "SELECT * FROM tasks WHERE opportunity_id=? AND status='open'",
            (opp["id"],)).fetchall()
        self.assertEqual(len(follow),1)
        self.assertEqual(follow[0]["task_type"],"opportunity_follow_quote_sample")
        self.assertEqual(follow[0]["due_date"],due)
        self.assertEqual((follow[0]["is_send"],follow[0]["requires_approval"]),(1,1))
        for _ in range(4):
            result=OTS.reconcile(self.conn,limit=50)
            self.assertEqual(result["stale_quote_validity_plans_repaired"]["repaired"],0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND status='open'",
            (opp["id"],)).fetchone()[0],1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox WHERE customer_id='CUS-P0'"
            " AND status='awaiting_approval'").fetchone()[0],0)

    def test_human_requested_validity_check_is_not_overwritten(self):
        opp=self.opp()
        self.sent_quote(opp["id"],"HUMAN","2026-10-23 14:13:00")
        OPS.update_opportunity(self.conn,opp["id"],{
            "next_action":"补齐已发报价有效期，再确定客户跟进",
            "next_action_at":"2026-11-06 10:00:00"},actor="web")
        fixed=OTS.reconcile(self.conn,limit=50)
        self.assertEqual(fixed["stale_quote_validity_plans_repaired"]["repaired"],0)
        rec=OPS.next_best_action(self.conn,opp["id"])
        self.assertEqual(rec["action"],"explicit_next_action")
        self.assertEqual(rec["due_at"],"2026-11-06 10:00:00")

    def test_quote_reply_after_sending_takes_priority_over_no_reply_cadence(self):
        opp=self.opp()
        self.sent_quote(opp["id"],"REPLIED","2026-10-23 14:13:00")
        self.conn.execute("""INSERT INTO events(
          id,customer_id,channel,direction,event_type,occurred_at_bj,created_at)
          VALUES('EVT-CLIENT-A','CUS-P0','email','in','客户回复',
                 '2026-10-24 10:00:00','2026-10-24')""")
        rec=OPS.next_best_action(self.conn,opp["id"])
        self.assertEqual(rec["action"],"explicit_next_action")
        self.assertIn("最新客户回复",rec["label"])

    def test_new_sent_quote_invalidates_stale_quote_followup_once(self):
        opp = self.opp()
        self.sent_quote(opp["id"], "A", "2026-10-20 09:00:00")
        first = OTS.materialize_opportunity(self.conn, opp["id"], actor="test")
        self.sent_quote(opp["id"], "B", "2026-10-23 09:00:00")
        second = OTS.materialize_opportunity(self.conn, opp["id"], actor="test")
        self.assertTrue(second["created"])
        self.assertNotEqual(second["task_id"], first["task_id"])
        old = self.conn.execute(
            "SELECT status FROM tasks WHERE id=?", (first["task_id"],)
        ).fetchone()
        self.assertEqual(old["status"], "cancelled")
        self.assertEqual(OTS.materialize_opportunity(self.conn, opp["id"], actor="test")["status"], "reused")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND status='open'",
            (opp["id"],),
        ).fetchone()[0], 1)

    def test_inflight_approval_prevents_stale_task_cancellation(self):
        opp = self.opp()
        self.sent_quote(opp["id"], "A", "2026-10-20 09:00:00")
        first = OTS.materialize_opportunity(self.conn, opp["id"], actor="test")
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,task_id,status,approval_status,
                                        to_addr,created_at,updated_at)
               VALUES('EML-REVIEW','CUS-P0',?,'awaiting_approval','awaiting_approval',
                      'buyer@example.test',?,?)""",
            (first["task_id"], now, now),
        )
        self.sent_quote(opp["id"], "B", "2026-10-23 09:00:00")
        result = OTS.materialize_opportunity(self.conn, opp["id"], actor="test")
        self.assertEqual(result["status"], "in_flight_outbox")
        self.assertFalse(result["created"])
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id=?", (first["task_id"],)
        ).fetchone()[0], "open")

    def test_customer_reply_after_quote_blocks_no_reply_draft(self):
        opp = self.opp()
        self.sent_quote(opp["id"], "A", "2026-10-22 09:00:00")
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,
                                  occurred_at_bj,created_at)
               VALUES('EVT-REPLIED','CUS-P0','email','in','客户回复',
                      '2026-10-23 10:00:00',?)""", (now,),
        )
        rec = OPS.next_best_action(self.conn, opp["id"])
        self.assertEqual(rec["action"], "explicit_next_action")
        self.assertEqual(rec["evidence_key"], "quote_reply:EVT-REPLIED")

    def test_sample_without_shipment_is_internal_and_delivery_unlocks_feedback(self):
        opp = self.opp()
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,opportunity_id,action,status,created_at,updated_at)
               VALUES('TASK-SAMPLE','CUS-P0',?,'sample request','done',?,?)""",
            (opp["id"], now, now),
        )
        self.conn.execute(
            """INSERT INTO opportunity_samples(
                  id,opportunity_id,customer_id,source_task_id,product_code,status,
                  created_at,updated_at)
               VALUES('SMP-1',?,'CUS-P0','TASK-SAMPLE','AO-1010',
                      'awaiting_shipment_confirmation',?,?)""",
            (opp["id"], now, now),
        )
        self.assertEqual(
            OPS.next_best_action(self.conn, opp["id"])["action"], "explicit_next_action"
        )
        self.conn.execute(
            """UPDATE opportunity_samples SET status='delivered',
                   shipped_at='2026-10-20 09:00:00',
                   delivered_at='2026-10-22 09:00:00',
                   feedback_due_at='2026-10-29 10:00:00' WHERE id='SMP-1'"""
        )
        rec = OPS.next_best_action(self.conn, opp["id"])
        self.assertEqual(rec["action"], "collect_trial_feedback")
        self.assertEqual(rec["due_at"], "2026-10-29 10:00:00")

    def test_multiple_samples_wait_for_all_before_customer_feedback(self):
        opp = self.opp()
        now = db.now_str()
        for idx, status in ((1, "delivered"), (2, "awaiting_shipment_confirmation")):
            tid = f"TASK-MS-{idx}"
            self.conn.execute(
                """INSERT INTO tasks(id,customer_id,opportunity_id,action,status,created_at,updated_at)
                   VALUES(?,'CUS-P0',?,'sample evidence','done',?,?)""",
                (tid, opp["id"], now, now),
            )
            self.conn.execute(
                """INSERT INTO opportunity_samples(
                      id,opportunity_id,customer_id,source_task_id,product_code,
                      status,delivered_at,feedback_due_at,created_at,updated_at)
                   VALUES(?,?,'CUS-P0',?,'AO-1010',?,?,?,?,?)""",
                (f"SMP-MS-{idx}", opp["id"], tid, status,
                 "2026-10-22 09:00:00" if status == "delivered" else None,
                 "2026-10-29 10:00:00" if status == "delivered" else None,
                 now, now),
            )
        rec = OPS.next_best_action(self.conn, opp["id"])
        self.assertEqual(rec["action"], "explicit_next_action")
        self.assertEqual(rec["evidence_key"], "sample:SMP-MS-2:awaiting_shipment_confirmation")
        self.conn.execute(
            """UPDATE opportunity_samples SET status='delivered',
                   delivered_at='2026-10-24 09:00:00',
                   feedback_due_at='2026-10-31 10:00:00'
               WHERE id='SMP-MS-2'"""
        )
        rec = OPS.next_best_action(self.conn, opp["id"])
        self.assertEqual(rec["action"], "collect_trial_feedback")
        self.assertEqual(rec["due_at"], "2026-10-29 10:00:00")

    def test_transition_from_research_to_commercial_does_not_repeat_research(self):
        opp = self.opp("researching")
        first = OTS.materialize_opportunity(self.conn, opp["id"], actor="test")
        self.assertEqual(self.conn.execute(
            "SELECT task_type FROM tasks WHERE id=?", (first["task_id"],)
        ).fetchone()[0], "opportunity_research_company")
        OPS.update_opportunity(self.conn, opp["id"], {"stage": "quote_sample"}, actor="test")
        second = OTS.materialize_opportunity(self.conn, opp["id"], actor="test")
        self.assertTrue(second["created"])
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id=?", (first["task_id"],)
        ).fetchone()[0], "cancelled")
        self.assertEqual(self.conn.execute(
            "SELECT task_type FROM tasks WHERE id=?", (second["task_id"],)
        ).fetchone()[0], "opportunity_explicit_action")

if __name__ == "__main__":
    unittest.main()
