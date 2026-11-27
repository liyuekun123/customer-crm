"""Owner-authored CRM drafts can bypass only a pending-intake AUTO hold.

All fixtures are synthetic; production is never written. The exception is
not an unsubscribe, hard-bounce or historical suppression override.
"""
import json
import sqlite3
import unittest
from unittest.mock import patch

import db
import email_outbox_service as EOS
import lanjing_initial_outreach_service as INITIAL
import manual_owner_intake_exclusion as INTAKE
import router_email as ROUTER


class ManualOwnerIntakeExclusionTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.cid="CUS-SYNTH"
        self.mid="EML-SYNTH"
        self.address="buyer@synthetic-example.test"
        self.conn.execute(
            """INSERT INTO customers(
                id,name,domain,country,status,excluded,exclude_reason,
                source_primary,owner_user_id,lifecycle_state,lifecycle_source)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (self.cid,"Synthetic Rubber Products","synthetic-example.test",
             "Sri Lanka","待背调",1,INTAKE.SOFT_INTAKE_REASON,
             "Customer Intake","usr_alex","do_not_contact",
             "customer-lifecycle-v1"))
        self.conn.execute(
            """INSERT INTO email_outbox(
                id,customer_id,to_addr,status,approval_status,subject,
                body_text,ai_metadata_json,created_at,updated_at,
                sales_owner_user_id,mailbox_account_id)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (self.mid,self.cid,self.address,"awaiting_approval",
             "awaiting_approval","TMQ supplier introduction",
             "We offer TMQ rubber antioxidant. Please forward to purchasing.",
             json.dumps({"manual_recipient_authorization":{
                 "source":"crm_user_editor","addresses":[self.address]}}),
             "2026-11-11 14:53:54","2026-11-11 14:53:54",
             "usr_alex","mail_alex_lanjing"))
        self.conn.execute(
            """INSERT INTO change_log(
                entity,entity_id,field,old_value,new_value,actor,changed_at)
               VALUES(?,?,?,NULL,?,?,?)""",
            ("email_outbox",self.mid,"created","awaiting_approval",
             "web","2026-11-11 14:53:54"))
        self.conn.commit()

    def row(self):
        return dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",(self.mid,)).fetchone())

    def customer(self):
        return dict(self.conn.execute(
            "SELECT * FROM customers WHERE id=?",(self.cid,)).fetchone())

    def test_human_crm_editor_may_override_only_auto_intake_hold(self):
        r=self.row();c=self.customer()
        self.assertTrue(INTAKE.permitted(self.conn,r,c))
        history={"restrictions":[],"historical_only":{}}
        self.assertIn("客户已暂停、排除或合并",
                      INITIAL._restriction_errors(c,history))
        self.assertNotIn("客户已暂停、排除或合并",
                          INITIAL._restriction_errors(
                              c,history,owner_manual_intake=True))
        with patch.object(ROUTER.LBC,"PUBLIC_BRAND","lanjing"):
            v=ROUTER._decode_approval_row(r,self.conn)
            self.assertTrue(v["owner_manual_intake_release"])
        # The client is still excluded for AUTONOMOUS prospecting.
        self.assertEqual(self.customer()["excluded"],1)

    def test_hard_exclusions_and_optout_cannot_be_overridden(self):
        r=self.row();c=self.customer()
        for override in [
            {"exclude_reason":"客户明确要求退订"},
            {"exclude_reason":"永久退信"},
            {"status":"不再开发"},
            {"status":"暂停"},
            {"stop_reason":"客户明确拒绝"},
            {"merged_into":"CUS-OTHER"},
            {"source_primary":"Other"},
            {"owner_user_id":"usr_other"},
            {"lifecycle_source":"human_explicit_block"},
        ]:
            with self.subTest(case=override):
                self.assertFalse(INTAKE.permitted(
                    self.conn,r,{**c,**override}))
        self.assertFalse(INTAKE.permitted(
            self.conn,{**r,"sales_owner_user_id":"usr_other"},c))
        self.assertFalse(INTAKE.permitted(
            self.conn,{**r,"customer_id":"CUS-OTHER"},c))

    def test_manual_metadata_alone_cannot_fake_audit(self):
        r=self.row();c=self.customer()
        self.conn.execute(
            "UPDATE change_log SET actor='worker' WHERE entity_id=?",(self.mid,))
        self.conn.commit()
        self.assertFalse(INTAKE.permitted(self.conn,r,c))
        self.conn.execute(
            "UPDATE change_log SET actor='web' WHERE entity_id=?",(self.mid,))
        self.conn.commit()
        self.assertTrue(INTAKE.permitted(self.conn,r,c))
        bad={**r,"to_addr":"other@synthetic-example.test"}
        self.assertFalse(INTAKE.permitted(self.conn,bad,c))
        bad={**r,"ai_provider":"codex"}
        self.assertFalse(INTAKE.permitted(self.conn,bad,c))

    def test_recipient_suppression_is_still_maintained(self):
        r=self.row();c=self.customer()
        self.assertTrue(INTAKE.permitted(self.conn,r,c))
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,email,is_do_not_send)
               VALUES('CON-SYNTH',?,?,1)""",
            (self.cid,self.address))
        self.conn.commit()
        contact=self.conn.execute(
            "SELECT is_do_not_send FROM contacts WHERE customer_id=?",
            (self.cid,)).fetchone()
        self.assertTrue(contact["is_do_not_send"])
        # The exception can only silence the soft COMPANY hold. Recipient
        # DNC stays enforced by independent initial/dispatch validators.
        self.assertTrue(INTAKE.permitted(self.conn,r,c))

if __name__=="__main__":
    unittest.main()
