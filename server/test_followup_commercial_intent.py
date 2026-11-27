"""Isolated Takkar-type regressions: full-thread intent vs simple D7 reminder."""
import sqlite3
import unittest

import followup_commercial_intent as POLICY
import email_followup_service as EFS
import task_work_service as WORK
import customer_cadence_service as CADENCE

FIRST=("Dear team, we supply antioxidants and UV absorbers for masterbatch. "
       "Could you introduce the colleague responsible for additive procurement?")
SECOND=("I am following up. Could you please forward this to whoever handles "
        "additive purchasing or technical evaluation?")
THIRD=("Could you point me to the colleague who handles polymer additive "
       "purchasing? We are a trading supplier based in China. "
       "If someone else handles this area please forward this note.")
FOURTH=("Please connect me to your purchasing colleague. "
        "We supply polymer additives and welcome any sourcing needs.")


class FollowupCommercialIntentTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE email_outbox (
              id TEXT,customer_id TEXT,to_addr TEXT,body_text TEXT,status TEXT,
              sent_at TEXT,mailbox_account_id TEXT);
            CREATE TABLE tasks (
              id TEXT,customer_id TEXT,status TEXT,task_type TEXT,note TEXT,
              kind TEXT,is_send INTEGER,rule_version TEXT,requires_approval INTEGER,
              auto_policy TEXT,policy_json TEXT,action TEXT,due_date TEXT,
              next_worker_at TEXT,worker_state TEXT,updated_at TEXT);
            CREATE TABLE change_log (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              entity TEXT,entity_id TEXT,field TEXT,old_value TEXT,new_value TEXT,
              actor TEXT,reason TEXT,worker_run_id TEXT,evidence_json TEXT,
              changed_at TEXT);
            CREATE TABLE contacts (
              id TEXT,customer_id TEXT,verified_at TEXT,is_do_not_send INTEGER,
              email TEXT,role TEXT,role_class TEXT);
        """)
        for i,body in enumerate((FIRST,SECOND,THIRD),1):
            self.conn.execute(
                """INSERT INTO email_outbox VALUES (?,?,?,?,?,?,?)""",
                (f"EML-TEST-{i}","CUS-TEST","info@fictional.test",body,
                 "sent",f"2026-11-{i+1:02d} 10:00:00","mail_alex_lanjing"))
        self.conn.execute(
            """INSERT INTO tasks VALUES (
                'TSK-TEST','CUS-TEST','open','no_reply_followup',
                '第三次跟进;需要审核历史转介',
                'follow_up',1,'task-rule-v1',1,'prepare_followup',
                '{"channel":"email","on_no_reply":"prepare_followup","requires_approval":true}',
                '发送跟进', '2026-11-30 11:30:00',
                '2026-11-30 11:30:00','pending','2026-11-15 10:00:00')""")
        self.task=dict(self.conn.execute("SELECT * FROM tasks").fetchone())
        self.addCleanup(self.conn.close)

    def history(self):
        return POLICY.sent_history(self.conn,"CUS-TEST","info@fictional.test",
                                   "mail_alex_lanjing")

    def test_three_paraphrased_referrals_are_same_intent_and_research_first(self):
        history=self.history()
        self.assertEqual(len(history),3)
        self.assertTrue(all("procurement_referral" in item["intents"] for item in history))
        self.assertEqual(POLICY.pre_decision(history,self.task,
                                            {"customer_replies":[]})["decision"],
                         "research_first")
        qa=POLICY.assess_draft(history,self.task,{"customer_replies":[]},FOURTH)
        self.assertEqual(qa["decision"],"research_first")
        self.assertIn("repeated_procurement_referral_no_incremental_value",qa["risk_flags"])
        self.assertEqual(qa["prior_referral_ids"],
                         ["EML-TEST-1","EML-TEST-2","EML-TEST-3"])

    def test_first_d7_reminder_can_reframe_without_new_product_evidence(self):
        history=self.history()[:1]
        pre=POLICY.pre_decision(history,self.task,{"customer_replies":[]})
        self.assertEqual(pre["decision"],"send_candidate")
        follow=POLICY.assess_draft(history,self.task,{"customer_replies":[]},FOURTH)
        self.assertEqual(follow["decision"],"send_candidate")
        self.assertNotIn("repeated_procurement_referral_no_incremental_value",
                         follow["risk_flags"])

    def test_customer_reply_or_different_contact_does_not_trigger_same_gateway_gate(self):
        self.assertEqual(POLICY.pre_decision(self.history(),self.task,
            {"customer_replies":[{"body_excerpt":"please send your offer"}]})["decision"],
            "send_candidate")
        other=POLICY.sent_history(self.conn,"CUS-TEST","buyer@fictional.test")
        self.assertFalse(other)
        self.conn.execute("UPDATE email_outbox SET status='awaiting_approval' WHERE id='EML-TEST-3'")
        self.assertEqual(len(self.history()),2)

    def test_quoted_old_referral_and_signature_are_not_new_author_intent(self):
        text=("Thank you for your previous note. We can discuss LSZH cable "
              "applications.\n\nBest regards, Alex\n"
              "------------------ Original Message ------------------\n"+FOURTH)
        self.assertNotIn("procurement_referral",POLICY.intents(text))
        self.assertIn("specific_application_or_grade",POLICY.intents(text))

    def test_trading_supplier_label_is_quality_risk_not_company_identity(self):
        self.assertIn("unnecessary_trading_supplier_label",
                      POLICY.assess_draft(self.history()[:1],self.task,
                          {"customer_replies":[]},THIRD)["risk_flags"])

    def test_research_transition_is_structured_research_not_send_or_human_queue(self):
        before=self.task
        audit=POLICY.summary(self.history())
        self.assertTrue(EFS._research_first_task(
            self.conn,before,"same_gateway_referral",audit))
        after=dict(self.conn.execute("SELECT * FROM tasks").fetchone())
        self.assertEqual(after["kind"],"waiting")
        self.assertEqual(after["task_type"],"contact_research")
        self.assertEqual(after["is_send"],0)
        self.assertEqual(after["requires_approval"],0)
        self.assertEqual(after["next_worker_at"],before["due_date"])
        self.assertEqual(after["status"],"open")
        classification=WORK.classify_task(after)
        self.assertEqual(classification["inferred_task_type"],"contact_research")
        self.assertTrue(classification["structured_rule_valid"])
        self.assertGreater(self.conn.execute(
            "SELECT count(*) FROM change_log").fetchone()[0],0)
        self.assertEqual(
            CADENCE._commercial_research_hold(self.conn,"CUS-TEST")["last_sent_id"],
            "EML-TEST-3")
        self.conn.execute(
            """INSERT INTO contacts VALUES (?,?,?,?,?,?,?)""",
            ("CON-BUYER","CUS-TEST","2099-01-01 10:00:00",0,
             "buyer@fictional.test","Purchasing Manager","purchasing"))
        self.assertIsNone(CADENCE._commercial_research_hold(self.conn,"CUS-TEST"))
        self.assertFalse(EFS._research_first_task(
            self.conn,before,"same_gateway_referral",audit))


if __name__=="__main__":
    unittest.main()
