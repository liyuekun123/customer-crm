"""Atomic manual info pause -> researched new buyer -> new RFC thread, fake DB."""
import os
import unittest
from unittest.mock import patch

from test_multi_sales_original_edits_m632 import OriginalScopedEditTests,IRIS
import lanjing_manual_info_followup as HANDOFF
import lanjing_generic_recipient_review as GENERIC
import lanjing_procurement_contact_research_service as PROCUREMENT
import customer_cadence_service as CADENCE
import email_outbox_service as EOS


class ManualInfoBuyerHandoffTests(unittest.TestCase):
    def setUp(self):
        self.env=patch.dict(os.environ,{
            "CRM_ACTIVE_COMPANY":"LANJING",
            "CRM_OUTBOUND_BRAND":"lanjing",
            "CRM_NATIVE_EMPLOYEE_ROUTING":"1",
            "CRM_4192_RETIRED":"1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.fx=OriginalScopedEditTests(
            "test_pause_generic_followup_starts_buyer_research_without_draft_or_send")
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        c=self.fx.conn
        c.execute(
            """INSERT INTO crm_user_preferences(user_id,default_email_account_id)
               VALUES(?,'mail_iris_mock')""",(IRIS,))
        c.commit()
        self.fx._prepare_info_followup_research_fixture()
        c.execute("UPDATE email_outbox SET task_id='TSK-I' "
                  "WHERE id='EML-IRIS'")
        c.commit()
        self.original=dict(c.execute(
            "SELECT * FROM email_outbox WHERE id='EML-IRIS'").fetchone())
        HANDOFF.request(c,IRIS,"EML-IRIS")
        c.commit()
        task=c.execute(
            "SELECT status,processing_state,done_at FROM tasks WHERE id='TSK-I'"
        ).fetchone()
        self.assertEqual(task["status"],"done")
        self.assertEqual(task["processing_state"],
                         "transferred_to_procurement_research")
        self.assertIsNotNone(task["done_at"])

    def _buyer(self,verified=True):
        self.fx.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,role_class,email,source,
                 verify_result,email_mx,verified_at,is_do_not_send,verify_note)
               VALUES('CON-NEW','CUS-IRIS','Jane Buyer','Procurement Manager',
                      '采购','jane@fictional.example.test',?,
                      ?,?,?,0,?)""",
            ("External Agent API:public_procurement_research:"
             "https://fictional.example.test/team",
             "通过" if verified else "待核验",
             1 if verified else None,
             "2026-11-26 09:00:00" if verified else None,
             "current_first_party_named_role_and_mx_verified"
             if verified else "external_agent_unverified_needs_research"))
        self.fx.conn.commit()

    def _author(self,c,customer,contact):
        self.assertEqual(contact["email"],"jane@fictional.example.test")
        return ("Polymer additive supply for masterbatch production",
                "Dear Jane,\n\nWe supply polymer additives and can share "
                "technical information. Would you be the person to discuss "
                "the purchasing requirements?","ai_provider")

    def test_no_verified_buyer_no_ai_call_and_bounded_terminal_result(self):
        self._buyer(verified=False)
        with patch("lanjing_verified_research_outreach_service._ai_first_touch_copy",
                   side_effect=AssertionError("must not spend writing tokens")):
            first=HANDOFF.reconcile_one(
                self.fx.conn,"EML-IRIS",today="2026-11-26")
            self.assertEqual(first["action"],"research")
            second=HANDOFF.reconcile_one(
                self.fx.conn,"EML-IRIS",today="2026-12-02")
        self.assertEqual(second["action"],"no_contact")
        self.assertEqual(self.fx.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],3)
        self.assertTrue(self.fx.row("email_outbox","EML-IRIS")["review_held_at"])
        self.assertEqual(self.fx.conn.execute(
            "SELECT state FROM lanjing_manual_info_followup_requests"
        ).fetchone()[0],"no_contact")
        self.assertEqual(self.fx.conn.execute(
            "SELECT state FROM lanjing_generic_prewrite_reviews "
            "WHERE customer_id='CUS-IRIS'").fetchone()[0],"closed")

    def test_manual_pause_survives_old_generic_review_deadline(self):
        first=self.fx.row("email_outbox","EML-IRIS")
        result=GENERIC.reconcile_pending(
            self.fx.conn,today=__import__("datetime").date(2026,12,7))
        self.assertIn("EML-IRIS",result["protected"])
        after=self.fx.row("email_outbox","EML-IRIS")
        self.assertEqual(after["review_held_at"],first["review_held_at"])
        self.assertEqual(after["content_hash"],first["content_hash"])
        self.assertIsNone(after["sent_at"])

    def test_generic_cadence_fenced_but_new_buyer_address_allowed(self):
        self.assertTrue(HANDOFF.paused_recipient(
            self.fx.conn,"CUS-IRIS","INFO@FICTIONAL.EXAMPLE.TEST"))
        self.assertFalse(HANDOFF.paused_recipient(
            self.fx.conn,"CUS-IRIS","jane@fictional.example.test"))
        self.fx.conn.execute(
            "UPDATE customers SET status='已发邮件' WHERE id='CUS-IRIS'")
        self.fx.conn.execute(
            "UPDATE email_outbox SET sent_at='2026-11-17 15:00:00' "
            "WHERE id='EML-OLDER'")
        self.fx.conn.commit()
        plan=CADENCE.plan_customer(self.fx.conn,"CUS-IRIS")
        self.assertFalse(plan["eligible"])
        self.assertEqual(plan["reason"],"manual_generic_contact_research_pause")

    def test_manual_request_reuses_existing_first_party_named_verifier(self):
        self._buyer(verified=False)
        # The SSRF guard deliberately rejects reserved .test URLs; use a
        # syntactically routable dummy .com host with the injected fetcher.
        self.fx.conn.execute(
            "UPDATE customers SET domain='fictional-polymer.com' "
            "WHERE id='CUS-IRIS'")
        self.fx.conn.execute(
            """UPDATE contacts
               SET email='jane@fictional-polymer.com',
                   source='External Agent API:public_procurement_research:'
                          || 'https://fictional-polymer.com/team',
                   notes='证据等级：已读取源页面'
               WHERE id='CON-NEW'""")
        self.fx.conn.commit()
        result=PROCUREMENT.verify_pending_named_for_generic_review(
            self.fx.conn,
            fetch_fn=lambda url,company:(
                "Fictional CUS-IRIS official directory lists "
                "Jane Buyer, Procurement Manager, "
                "jane@fictional-polymer.com for purchasing."),
            check_fn=lambda email,check_mx=True:{
                "result":"通过","mx_status":"ok"},
            limit=2)
        self.assertEqual(result["verified"],1)
        chosen,_=HANDOFF._verified_new_recipient(
            self.fx.conn,"CUS-IRIS","info@fictional.example.test")
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["email"],"jane@fictional-polymer.com")

    def test_new_verified_recipient_gets_separate_thread_once(self):
        self._buyer()
        # Fake company test fixture lacks the production Company Scope seal;
        # bypass ONLY that unrelated fake scope check, while real draft
        # construction, frozen personal identity, hash, quote, SMTP and
        # approval fields remain exercised.
        with patch("lanjing_initial_outreach_service.approval_errors",
                   return_value=[]):
            first=HANDOFF.reconcile_one(
                self.fx.conn,"EML-IRIS",author=self._author,
                today="2026-11-26")
        self.assertEqual(first["action"],"drafted")
        self.assertTrue(first["created"])
        new=self.fx.row("email_outbox",first["new_email_id"])
        old=self.fx.row("email_outbox","EML-IRIS")
        self.assertEqual(new["customer_id"],"CUS-IRIS")
        self.assertEqual(new["contact_id"],"CON-NEW")
        self.assertEqual(new["to_addr"],"jane@fictional.example.test")
        self.assertEqual(new["sales_owner_user_id"],IRIS)
        self.assertEqual(new["mailbox_account_id"],"mail_iris_mock")
        self.assertEqual(new["status"],"awaiting_approval")
        self.assertEqual(new["approval_status"],"awaiting_approval")
        self.assertIsNone(new["in_reply_to"])
        self.assertIn(new["references_json"],(None,"","[]"))
        for field in ("approved_at","scheduled_at","sent_at",
                      "smtp_message_id","email_mcp_msgid","review_held_at"):
            self.assertIsNone(new[field],field)
        self.assertEqual(new["content_hash"],EOS.compute_content_hash(new))
        self.assertEqual(self.fx.conn.execute(
            "SELECT state FROM lanjing_generic_prewrite_reviews "
            "WHERE customer_id='CUS-IRIS'").fetchone()[0],"closed")
        self.assertIn("Iris",new["body_text"])
        self.assertNotIn("Re:",new["subject"])
        self.assertEqual(old["review_held_at"] is not None,True)
        self.assertEqual(old["to_addr"],self.original["to_addr"].replace(
            "testbuyer@example.test","info@fictional.example.test"))
        self.assertEqual(old["body_text"],self.original["body_text"])
        self.assertEqual(old["content_hash"],self.original["content_hash"])
        self.assertEqual(old["status"],"awaiting_approval")
        self.assertIsNone(old["sent_at"])
        count=self.fx.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0]
        repeated=HANDOFF.reconcile_one(
            self.fx.conn,"EML-IRIS",author=lambda *_:self.fail(
                "must not call Provider twice"),today="2026-11-27")
        self.assertFalse(repeated["created"])
        self.assertEqual(repeated["new_email_id"],new["id"])
        self.assertEqual(self.fx.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],count)

    def test_duplicate_recipient_or_new_customer_reply_requires_human(self):
        self._buyer()
        self.fx.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,to_addr,status)
               VALUES('EML-NAMED-OLD','CUS-IRIS',
                      'jane@fictional.example.test','sent')""")
        self.fx.conn.commit()
        result=HANDOFF.reconcile_one(
            self.fx.conn,"EML-IRIS",author=lambda *_:self.fail(
                "must not generate duplicate"),today="2026-11-26")
        self.assertEqual(result["action"],"needs_human")
        self.assertEqual(self.fx.conn.execute(
            "SELECT state FROM lanjing_manual_info_followup_requests"
        ).fetchone()[0],"needs_human")

    def test_wrong_sender_stops_before_provider(self):
        self._buyer()
        self.fx.conn.execute(
            "UPDATE customers SET owner_user_id='usr_alex' WHERE id='CUS-IRIS'")
        self.fx.conn.commit()
        out=HANDOFF.reconcile_one(
            self.fx.conn,"EML-IRIS",author=lambda *_:self.fail(
                "must not call Provider"),today="2026-11-26")
        self.assertEqual(out["action"],"needs_human")
        self.assertEqual(out["reason"],"company_or_owner_changed")


if __name__=="__main__":
    unittest.main()
