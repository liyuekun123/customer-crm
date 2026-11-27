"""Four incident regressions: synthetic only, no real Provider or send."""
from datetime import datetime
from unittest.mock import patch
import os
import tempfile
import unittest

import db
import lanjing_retained_lifecycle_reconcile as L
import lanjing_bounce_cadence_reconcile as B
import cadence_policy_owner_service as OWNER
import opportunity_task_service as OTS
import lanjing_verified_research_outreach_service as COPY


class ReportedIncidentRegressions(unittest.TestCase):
    def setUp(self):
        f,self.path=tempfile.mkstemp(prefix="incident4-",suffix=".db")
        os.close(f)
        self.addCleanup(lambda:os.path.exists(self.path) and os.unlink(self.path))
        self.conn=db.get_conn(self.path)
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.conn.execute("""CREATE TABLE IF NOT EXISTS lanjing_history_links(
            lanjing_customer_id TEXT PRIMARY KEY,legacy_customer_id TEXT)""")
        for cid,stage in (("CUS-A","待开发"),("CUS-P","暂停")):
            self.conn.execute("""INSERT INTO customers(
                id,name,domain,status,created_at,updated_at)
                VALUES(?,?,'test.invalid',?,'2026-10-20','2026-10-20')""",
                (cid,"Synthetic "+cid,stage))
        self.conn.commit()

    def test_previous_false_review_flags_and_actions_are_cleared(self):
        self.conn.execute("""INSERT INTO tasks(id,customer_id,task_type,
         status,processing_state,action,kind,requires_approval,is_send,created_at)
         VALUES('TASK-OLD','CUS-P','first_touch','open','needs_human',
         '审核官网新客户首封开发邮件','action',1,0,'2026-10-20')""")
        self.conn.execute("""INSERT INTO tasks(id,customer_id,task_type,
         status,processing_state,action,kind,requires_approval,is_send,created_at)
         VALUES('TASK-UNCERTAIN','CUS-A','first_touch','open','needs_human',
         '核对或更换有效采购联系人后再推进澜晶邮件','waiting',1,0,'2026-10-20')""")
        self.conn.execute("""INSERT INTO email_outbox(
         id,customer_id,task_id,status,approval_status,created_at)
         VALUES('EML-U','CUS-A','TASK-UNCERTAIN','delivery_unconfirmed',
         'revoked','2026-10-20')""")
        self.conn.commit()
        result=L.reconcile(self.conn,apply=True)
        self.assertEqual(result["issues"],2)
        rows={x["id"]:dict(x) for x in self.conn.execute(
            "SELECT id,action,requires_approval,kind,processing_state FROM tasks")}
        self.assertEqual(rows["TASK-OLD"]["requires_approval"],0)
        self.assertNotIn("审核官网",rows["TASK-OLD"]["action"])
        self.assertIn("投递",rows["TASK-UNCERTAIN"]["action"])
        self.assertEqual(rows["TASK-UNCERTAIN"]["kind"],"action")
        self.assertEqual(self.conn.execute(
            "SELECT status FROM email_outbox WHERE id='EML-U'").fetchone()[0],
            "delivery_unconfirmed")
        self.assertEqual(L.reconcile(self.conn,apply=True)["issues"],0)

    def test_bounce_closes_no_reply_without_disabling_customer(self):
        self.conn.execute("""INSERT INTO email_outbox(
         id,customer_id,status,approval_status,sent_at,delivery_status,
         last_bounce_reason,created_at)
         VALUES('EML-SENT','CUS-A','sent','approved',
         '2026-10-27 18:00:00','bounced',
         '550 5.7.1 Message rejected: sender domain is blocklisted',
         '2026-10-27')""")
        self.conn.execute("""INSERT INTO tasks(
         id,customer_id,task_type,status,processing_state,kind,
         is_send,requires_approval,due_date,created_at)
         VALUES('TASK-NOREPLY','CUS-A','no_reply_followup',
         'open','idle','follow_up',1,1,'2026-10-30',
         '2026-10-27')""")
        self.conn.commit()
        self.assertEqual(OWNER.decision(self.conn,"CUS-A")["reason"],
                         "latest_outbound_bounced")
        preview=B.reconcile(self.conn,apply=False)
        self.assertEqual(preview["closed"][0]["reason"],
                         "sender_transport_block")
        result=B.reconcile(self.conn,apply=True)
        self.assertEqual(len(result["closed"]),1)
        task=self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id='TASK-NOREPLY'"
        ).fetchone()
        self.assertEqual(task[:],("cancelled","bounce_invalidated"))
        self.assertEqual(self.conn.execute(
            "SELECT status,excluded FROM customers WHERE id='CUS-A'"
        ).fetchone()[:],("待开发",0))
        self.assertEqual(B.reconcile(self.conn,apply=True)["closed"],[])

    def test_two_open_opportunities_get_internal_due_not_fake_customer_send(self):
        for suffix in ("1","2"):
            self.conn.execute("""INSERT INTO sales_opportunities(
             id,customer_id,title,stage,priority,created_at,updated_at)
             VALUES(?,?,'Synthetic quote','quote_sample','normal',
             '2026-10-20','2026-10-20')""",
             ("OPP-"+suffix,"CUS-A" if suffix=="1" else "CUS-P"))
        self.conn.commit()
        at=datetime(2026,10,27,22,10)
        once=OTS.reconcile_missing_next_action_dates(self.conn,now=at)
        self.assertEqual(once["filled"],2)
        for op in self.conn.execute(
            "SELECT next_action,next_action_at FROM sales_opportunities"):
            self.assertIn("内部核实",op["next_action"])
            self.assertEqual(op["next_action_at"],"2026-10-28 10:00:00")
        self.assertEqual(OTS.reconcile_missing_next_action_dates(
            self.conn,now=at)["filled"],0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_sender_identity_guard_uses_actual_alex_or_iris_owner(self):
        alex={"user_id":"usr_alex",
              "sender_display_name":"Alex Li",
              "sender_email":"alex@lanjingchemical.com"}
        iris={"user_id":"usr_iris",
              "sender_display_name":"Iris Sun",
              "sender_email":"iris@lanjingchemical.com"}
        customer={"id":"CUS-SYN","owner_user_id":"usr_alex"}
        self.assertFalse(COPY._wrong_employee_sender_in_ai_body(
            "Best regards, Alex Li",alex,customer))
        self.assertFalse(COPY._wrong_employee_sender_in_ai_body(
            "Best regards, Alex Li",None,customer))
        self.assertTrue(COPY._wrong_employee_sender_in_ai_body(
            "Best regards, Alex Li",iris,customer))
        self.assertTrue(COPY._wrong_employee_sender_in_ai_body(
            "Best regards, Iris Sun",alex,customer))
        self.assertFalse(COPY._wrong_employee_sender_in_ai_body(
            "Best regards, Iris Sun",iris,{"owner_user_id":"usr_iris"}))
        self.assertFalse(COPY._wrong_employee_sender_in_ai_body(
            "Please see the current product range",alex,customer))

    def test_alex_sender_prompt_does_not_prohibit_alex_and_protects_iris(self):
        customer={"id":"CUS-A","name":"Synthetic CUS-A",
                  "owner_user_id":"usr_alex",
                  "domain":"test.invalid","country":"Germany",
                  "customer_type":"polymer"}
        contact={"id":"CON-A","email":"buyer@test.invalid",
                 "role_class":"采购","source":"mock","verify_result":"通过"}
        proposal={"suggested_subject":"Synthetic additive supply discussion",
                  "suggested_body":("Hello. We supply a range of polymer "
                         "additive families and can share specifications "
                         "for relevant applications. Best regards, Alex Li"),
                  "confidence":0.1,"focus_products":[],"risk_flags":[]}
        seen=[]
        sender={"user_id":"usr_alex","sender_display_name":"Alex Li",
                "sender_email":"alex@lanjingchemical.com",
                "mailbox_account_id":"mail_alex_test",
                "signature_hash":"synthetic_sig"}
        with patch.object(COPY.AIP,"provider_status",
                          return_value={"mode":"codex","callable":True}),\
             patch.object(COPY.AIP,"current_model",
                          return_value="fixture-identity"),\
             patch.object(COPY.LBC,"provider_context",
                          return_value={"customer_copy_policy":{"mandatory":True}}),\
             patch("provider_skill_retrieval.source_revision",
                   return_value="synthetic-source"),\
             patch("multi_sales_email_policy.ai_sender_context",
                   return_value=sender),\
             patch.object(COPY.AIP,"generate_initial_outreach",
                          side_effect=lambda ctx:seen.append(ctx) or proposal):
            evidence={}
            result=COPY._ai_first_touch_copy(
                self.conn,customer,contact,
                warm_context={"full_historical_relationship":{
                    "historical_company":"LUOKE",
                    "explicit_customer_referral":{"known":False}}},
                rejection_info=evidence,trial_inquiry_mode=True)
        self.assertTrue(seen)
        # A self-reported confidence score is soft editorial advice only.
        self.assertEqual(result[2],"ai_provider")
        self.assertNotIn("wrong_employee_sender_in_ai_body",
                         evidence.get("reasons") or [])
        self.assertIn("Alex Li",seen[0]["constraints"][0])
        self.assertNotIn("not Alex Li",seen[0]["constraints"][0])
    def test_provider_self_risk_does_not_create_a_false_rejected_cache(self):
        customer={"id":"CUS-A","name":"Synthetic CUS-A",
                  "domain":"test.invalid","country":"Germany",
                  "customer_type":"polymer"}
        contact={"id":"CON-A","email":"buyer@test.invalid",
                 "name":"Synthetic Buyer","role_class":"采购",
                 "source":"mock","verify_result":"通过",
                 "verified_at":"2026-10-27","is_do_not_send":0}
        warm={"full_historical_relationship":{
                  "historical_company":"LUOKE",
                  "explicit_customer_referral":{"known":False}},
              "allowed_products":[]}
        fake_result={"suggested_subject":"Synthetic mail",
                     "suggested_body":"Please examine polymer additives.",
                     "confidence":0.5,"focus_products":[],
                     "risk_flags":["unsupported_outreach_claim"]}
        with patch.object(COPY.AIP,"provider_status",
                          return_value={"mode":"codex","callable":True}),\
             patch.object(COPY.AIP,"current_model",return_value="model-fixture"),\
             patch.object(COPY.LBC,"provider_context",
                          return_value={"customer_copy_policy":{"mandatory":True}}),\
             patch("provider_skill_retrieval.source_revision",
                   return_value="unchanged-skill"),\
             patch.object(COPY.AIP,"generate_initial_outreach",
                          return_value=fake_result) as provider:
            one=COPY._ai_first_touch_copy(
                self.conn,customer,contact,warm_context=warm)
            # Last-worker bookkeeping / repeated MX timestamp verification
            # is NOT new commercial evidence and must not re-bill a customer.
            two=COPY._ai_first_touch_copy(
                self.conn,{**customer,"updated_at":"2026-10-27 22:00"},
                {**contact,"verified_at":"2026-10-27 22:01"},
                warm_context=warm)
        self.assertEqual(one[2],"ai_provider")
        self.assertEqual(two[2],"ai_provider")
        self.assertEqual(provider.call_count,2)
        row=self.conn.execute("""SELECT rejected_count,attempt_count
            FROM provider_copy_yield WHERE customer_id='CUS-A'
            AND task_name='generate_initial_outreach_v1:central_copy_gate'
            """).fetchone()
        self.assertEqual(row[:],(0,2))


if __name__=="__main__":
    unittest.main()
