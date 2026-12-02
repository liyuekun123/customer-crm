"""Mock/temporary DB only: QEV cache, old queue and pending invalid protection."""
import sqlite3, unittest
from unittest.mock import patch
import db
import quickemailverification_service as Q
import qev_delivery_policy as P
import multi_sales_iris_dispatch_proof as PHYSICAL
import lanjing_held_review_policy as HELD

class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        self.addCleanup(self.c.close)
        db.init_db(self.c);Q.ensure_schema(self.c)
        self.c.execute("INSERT INTO customers(id,name,status) VALUES('CUS-X','Synthetic Company','待开发')")
        self.c.execute("""INSERT INTO crm_qev_verifications(email,status,verdict,checked_at,valid_until,updated_at,safe_to_send,accept_all,role_email,disposable)
            VALUES('bad@example.test','blocked','invalid','2026-11-26 13:00:00','2026-11-27 00:00:00','2026-11-26 13:00:00',0,0,0,0),
                  ('good@example.test','passed','valid','2026-11-26 13:00:00','2026-11-27 00:00:00','2026-11-26 13:00:00',1,0,0,0)""")
        self.c.execute("INSERT INTO crm_qev_api_audit(email,requested_at,result) VALUES('bad@example.test','2026-11-26 12:59:59','blocked'),('good@example.test','2026-11-26 12:59:59','passed')")
    def test_qev_checks_to_only_including_duplicate_and_multiple_to(self):
        row={"customer_id":"CUS-X","to_addr":"good@example.test"}
        self.assertEqual(P.errors(self.c,row),[])
        for cc in ("missing@example.test","bad@example.test","Iris <iris@example.test>, bad@example.test"):
            with self.subTest(cc=cc):
                self.assertEqual(P.errors(self.c,{**row,"cc":cc}),[])
                self.assertEqual(P.invalid_addresses(self.c,{**row,"cc":cc}),[])
        self.assertTrue(P.errors(self.c,{**row,"to_addr":"missing@example.test"}))
        self.assertTrue(P.errors(self.c,{**row,"to_addr":"bad@example.test","cc":"bad@example.test"}))
        self.assertEqual(P.invalid_addresses(self.c,{**row,"to_addr":"good@example.test, Bad <bad@example.test>"}),["bad@example.test"])
        self.assertEqual(self.c.execute("SELECT count(*) FROM crm_qev_api_audit").fetchone()[0],2)

    def test_cc_real_temporary_delivery_failure_is_independent_of_qev(self):
        row={"customer_id":"CUS-X","to_addr":"good@example.test","cc":"missing@example.test"}
        with patch("temporary_delivery_policy.cooldown",side_effect=lambda conn,addr,*args,**kw:
                   {"until":"2030-01-01 09:00:00"} if addr=="missing@example.test" else None):
            reasons=P.errors(self.c,row)
        self.assertEqual(len(reasons),1)
        self.assertIn("临时投递失败",reasons[0])
        self.assertNotIn("QEV",reasons[0])

    def test_cc_only_invalid_does_not_hold_or_cancel_customer_draft(self):
        self.c.execute("""INSERT INTO email_outbox(id,customer_id,to_addr,cc,status,approval_status,body_text,content_hash)
            VALUES('EML-CC','CUS-X','good@example.test','bad@example.test','awaiting_approval','awaiting_approval','keep','digest')""")
        self.assertEqual(P.hold_unapproved(self.c),[])
        self.assertIsNone(self.c.execute("SELECT review_held_at FROM email_outbox WHERE id='EML-CC'").fetchone()[0])
        self.assertEqual(P.invalid_addresses(self.c,dict(self.c.execute("SELECT * FROM email_outbox WHERE id='EML-CC'").fetchone())),[])
    def test_old_draft_and_physical_queue_admission(self):
        self.c.execute("""INSERT INTO email_outbox(id,customer_id,to_addr,status,approval_status,body_text,content_hash)
            VALUES('EML-X','CUS-X','bad@example.test','awaiting_approval','awaiting_approval','keep','digest')""")
        self.assertEqual(P.hold_unapproved(self.c),["EML-X"])
        self.assertEqual(P.hold_unapproved(self.c),[])
        self.assertFalse(HELD.manual_resume_allowed(self.c,"EML-X"))
        self.assertTrue(P.recovery_hold(self.c,"EML-X"))
        self.assertEqual(self.c.execute("SELECT body_text,content_hash FROM email_outbox WHERE id='EML-X'").fetchone()[:],("keep","digest"))
        self.c.execute("UPDATE email_outbox SET status='scheduled',approval_status='approved',review_held_at=NULL WHERE id='EML-X'")
        with self.assertRaisesRegex(PHYSICAL.ApprovalProofError,"QEV.*无效"):
            PHYSICAL.verify(self.c,{"external_id":"EML-X","approved":True},mode="schedule")
        with self.assertRaisesRegex(PHYSICAL.ApprovalProofError,"QEV.*无效"):
            PHYSICAL.verify(self.c,{"external_id":"EML-X","approved":True},mode="send")
        self.assertEqual(P.hold_unapproved(self.c),[])
    def test_temporal_outcome_stats(self):
        for id,addr,at,state in (("EML-OLD","bad@example.test","2026-11-26 12:00:00","bounced"),("EML-NEW","bad@example.test","2026-11-26 14:00:00","bounced"),("EML-OK","good@example.test","2026-11-26 14:00:00","smtp_accepted_all")):
            self.c.execute("INSERT INTO email_outbox(id,customer_id,to_addr,status,sent_at,delivery_status) VALUES(?,'CUS-X',?,'sent',?,?)",(id,addr,at,state))
        r=P.outcome_stats(self.c)
        self.assertEqual(r["invalid_sent"],1)
        self.assertEqual(r["invalid_bounced"],1)
        self.assertEqual(r["valid_no_bounce_observed"],1)


    def test_cancelled_invalid_cannot_create_old_recipient_clone(self):
        import multi_sales_cancelled_review_m700 as RESTORE
        old={"id":"EML-X","customer_id":"CUS-X","status":"cancelled","approval_status":"revoked",
             "sales_owner_user_id":"usr_alex","mailbox_account_id":"mail_x","email_mcp_msgid":"<x@example.test>","to_addr":"bad@example.test"}
        r=RESTORE.create(self.c,old,"usr_alex")
        self.assertIsNone(r["new_id"])
        self.assertEqual(r["skip_reason"],"qev_invalid_requires_alternative_contact")
        self.assertEqual(self.c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
