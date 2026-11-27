"""Owner-scoped parallel procurement development, fake customer and mail only."""
import os
import unittest
from unittest.mock import patch

from test_multi_sales_original_edits_m632 import OriginalScopedEditTests,IRIS
import lanjing_manual_info_followup as HANDOFF
import email_outbox_service as EOS
import multi_sales_original_views_m631 as VIEWS


class ParallelInfoMultiContactTests(unittest.TestCase):
    def setUp(self):
        env=patch.dict(os.environ,{
            "CRM_ACTIVE_COMPANY":"LANJING",
            "CRM_OUTBOUND_BRAND":"lanjing",
            "CRM_NATIVE_EMPLOYEE_ROUTING":"1",
            "CRM_4192_RETIRED":"1",
        })
        env.start();self.addCleanup(env.stop)
        self.fx=OriginalScopedEditTests(
            "test_pause_generic_followup_starts_buyer_research_without_draft_or_send")
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.conn=self.fx.conn
        self.conn.execute(
            """INSERT INTO crm_user_preferences(user_id,default_email_account_id)
               VALUES(?,'mail_iris_mock')""",(IRIS,))
        self.conn.commit()
        self.fx._prepare_info_followup_research_fixture()
        self.conn.execute(
            "UPDATE email_outbox SET task_id='TSK-I' WHERE id='EML-IRIS'")
        self.conn.commit()

    def _contact(self,n,*,verified=True,shared_sales=False):
        email=(f"sales{n}@fictional.example.test" if shared_sales else
               f"buyer{n}@fictional.example.test")
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,role_class,email,source,verify_result,
                 email_mx,verified_at,is_do_not_send,verify_note)
               VALUES(?,?,?,?,'采购',?,?,?,?,?,0,?)""",
            (f"CON-BUYER-{n}","CUS-IRIS",
             None if shared_sales else f"Buyer Person {n}",
             "Procurement Manager",email,
             "External Agent API:public_procurement_research:"
             "https://fictional.example.test/team",
             "通过" if verified else "待核验",
             1 if verified else None,
             "2026-11-26 10:00:00" if verified else None,
             "current_first_party_named_role_and_mx_verified"
             if verified else "external_agent_unverified_needs_research"))
        self.conn.commit()

    @staticmethod
    def _author(c,customer,contact):
        return ("Polymer additive product supply",
                "Dear Procurement Team,\n\nWe can offer polymer "
                "additives and share technical documentation. "
                "Would you handle these purchases?","ai_provider")

    def _start(self,n=3):
        result=HANDOFF.request_parallel(
            self.conn,IRIS,"EML-IRIS",max_contacts=n)
        self.conn.commit()
        return result

    def test_named_person_email_can_research_while_held_without_resuming_old_draft(self):
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,email,
                                      source,verify_result,email_mx,verified_at)
               VALUES('CON-NAMED-OLD','CUS-IRIS','Example Account Manager',
                      'Account Manager','manager@fictional.example.test',
                      'Agent官网研究:https://fictional.example.test/team',
                      '通过',1,'2026-11-26 10:00:00')""")
        self.conn.execute(
            """UPDATE email_outbox SET
                 to_addr='manager@fictional.example.test',
                 contact_id='CON-NAMED-OLD',
                 review_held_at='2026-11-26 12:00:00',
                 updated_at='2026-11-26 12:00:00'
               WHERE id='EML-IRIS'""")
        self.conn.commit()
        old=self.fx.row("email_outbox","EML-IRIS")
        accepted=self._start()
        self.assertTrue(accepted["held"])
        self.assertEqual(accepted["mode"],"parallel")
        self.assertFalse(self._start()["changed"])
        self.assertEqual(self.fx.row("email_outbox","EML-IRIS"),old)
        self._contact(1)
        with patch("lanjing_initial_outreach_service.approval_errors",
                   return_value=[]):
            generated=HANDOFF.reconcile_one(
                self.conn,"EML-IRIS",author=self._author,today="2026-11-26")
        self.assertTrue(generated["created"],generated)
        new=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",
            (generated["new_email_id"],)).fetchone())
        self.assertEqual(new["status"],"awaiting_approval")
        self.assertIsNone(new["in_reply_to"])
        self.assertEqual(self.fx.row("email_outbox","EML-IRIS"),old)

    def test_no_existing_sent_email_required_for_personal_research(self):
        self.conn.execute(
            "UPDATE email_outbox SET status='cancelled'"
            " WHERE customer_id='CUS-IRIS' AND status='sent'")
        self.conn.commit()
        result=self._start()
        self.assertTrue(result["research_requested"])
        self.assertEqual(result["research_state"],"queued")

    def test_new_independent_named_contact_cannot_spend_ai_before_qev_pass(self):
        self._start()
        self._contact(1,verified=True)
        before=self.fx.row("email_outbox","EML-IRIS")
        with (
            patch.dict(os.environ,{
                "CRM_QEV_REQUIRE_BEFORE_AI":"1",
                "CRM_QEV_API_KEY":"synthetic-only"}),
            patch("company_runtime_scope.active_company",
                  return_value="LANJING")
        ):
            outcome=HANDOFF.reconcile_one(
                self.conn,"EML-IRIS",
                author=lambda *_:self.fail("AI called before QEV pass"),
                today="2026-11-26")
        self.assertFalse(outcome["created"])
        self.assertIn(outcome["action"],("research","verifying"))
        self.assertEqual(self.fx.row("email_outbox","EML-IRIS"),before)
        row=self.conn.execute(
            "SELECT status FROM crm_qev_verifications "
            "WHERE email='buyer1@fictional.example.test'").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["status"],"queued")

    def test_start_idempotent_preserves_live_info_approval_task_and_cadence(self):
        before=self.fx.row("email_outbox","EML-IRIS")
        task_before=dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-I'").fetchone())
        new=self._start()
        again=self._start()
        self.assertEqual(new["mode"],"parallel")
        self.assertTrue(new["changed"])
        self.assertFalse(again["changed"])
        self.assertFalse(HANDOFF.paused_recipient(
            self.conn,"CUS-IRIS","info@fictional.example.test"))
        self.assertEqual(self.fx.row("email_outbox","EML-IRIS"),before)
        self.assertEqual(dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-I'").fetchone()),task_before)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM lanjing_manual_info_followup_requests"
        ).fetchone()[0],1)
        self.assertEqual(self.conn.execute(
            "SELECT mode,max_contacts FROM lanjing_manual_info_followup_requests"
        ).fetchone()["max_contacts"],3)

    def test_request_visible_in_owner_review_before_and_after_original_sent(self):
        before=self.fx.row("email_outbox","EML-IRIS")
        self._start()
        initial=VIEWS.approvals(self.conn,IRIS,sent_history_limit=0)
        original=next(x for x in initial["items"] if x["id"]=="EML-IRIS")
        p=original["manual_info_handoff"]
        self.assertEqual(p["mode"],"parallel")
        self.assertEqual(p["max_contacts"],3)
        self.assertEqual(p["request_research_calls"],0)
        self.assertEqual(p["research_worker"]["status"],"deferred")
        self.assertTrue(p["requested_at"])
        summary=next(x for x in initial["parallel_research"]
                     if x["id"]=="EML-IRIS")
        self.assertEqual(summary["manual_info_handoff"]["state"],"research")
        # Research is NOT allowed to lose its UI card when the original
        # info thread moves out of the approval queue into Sent.
        self.conn.execute(
            """UPDATE email_outbox SET status='sent',
               sent_at='2026-11-26 11:30:00'
               WHERE id='EML-IRIS'""")
        self.conn.commit()
        afterward=VIEWS.approvals(self.conn,IRIS,sent_history_limit=0)
        self.assertFalse(any(x["id"]=="EML-IRIS" for x in afterward["items"]))
        found=next(x for x in afterward["parallel_research"]
                   if x["id"]=="EML-IRIS")
        self.assertEqual(found["status"],"sent")
        self.assertEqual(found["manual_info_handoff"]["mode"],"parallel")
        self.assertFalse(HANDOFF.paused_recipient(
            self.conn,"CUS-IRIS","info@fictional.example.test"))
        other=VIEWS.approvals(self.conn,"usr_alex",sent_history_limit=0)
        self.assertFalse(any(x["id"]=="EML-IRIS"
                             for x in other["parallel_research"]))
        self.assertEqual(before["customer_id"],found["customer_id"])

    def test_new_draft_visible_with_verified_contact_details_and_link(self):
        self._start()
        self._contact(1)
        with patch("lanjing_initial_outreach_service.approval_errors",
                   return_value=[]):
            created=HANDOFF.reconcile_one(
                self.conn,"EML-IRIS",author=self._author,today="2026-11-26")
        self.assertTrue(created["created"])
        after=VIEWS.approvals(self.conn,IRIS,sent_history_limit=0)
        p=next(x for x in after["parallel_research"]
               if x["id"]=="EML-IRIS")["manual_info_handoff"]
        self.assertEqual(len(p["targets"]),1)
        target=p["targets"][0]
        self.assertEqual(target["contact_name"],"Buyer Person 1")
        self.assertEqual(target["contact_role"],"Procurement Manager")
        self.assertEqual(target["new_email_id"],created["new_email_id"])
        self.assertEqual(p["state"],"drafted_partial")

    def test_create_three_distinct_buyer_threads_without_changing_old_mail(self):
        self._start()
        for n in (1,2,3):
            self._contact(n)
        old=self.fx.row("email_outbox","EML-IRIS")
        task=dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-I'").fetchone())
        with patch("lanjing_initial_outreach_service.approval_errors",
                   return_value=[]):
            outcomes=[
                HANDOFF.reconcile_one(self.conn,"EML-IRIS",
                                      author=self._author,today="2026-11-26")
                for _ in range(3)]
        self.assertEqual([x["action"] for x in outcomes],
                         ["drafted_partial","drafted_partial","complete"])
        self.assertEqual([x["draft_count"] for x in outcomes],[1,2,3])
        targets=HANDOFF._parallel_targets(self.conn,"EML-IRIS")
        self.assertEqual(len(targets),3)
        self.assertEqual(len({t["contact_id"] for t in targets}),3)
        self.assertEqual(len({t["new_email_id"] for t in targets}),3)
        for t in targets:
            mail=self.fx.row("email_outbox",t["new_email_id"])
            self.assertEqual(mail["customer_id"],"CUS-IRIS")
            self.assertEqual(mail["contact_id"],t["contact_id"])
            self.assertEqual(mail["sales_owner_user_id"],IRIS)
            self.assertEqual(mail["mailbox_account_id"],"mail_iris_mock")
            self.assertEqual(mail["status"],"awaiting_approval")
            self.assertEqual(mail["approval_status"],"awaiting_approval")
            self.assertIsNone(mail["in_reply_to"])
            self.assertIn(mail["references_json"],(None,"","[]"))
            self.assertIsNone(mail["approved_at"])
            self.assertIsNone(mail["scheduled_at"])
            self.assertIsNone(mail["sent_at"])
            self.assertIsNone(mail["smtp_message_id"])
            self.assertEqual(mail["content_hash"],EOS.compute_content_hash(mail))
            self.assertIn("Iris",mail["body_text"])
        self.assertEqual(self.fx.row("email_outbox","EML-IRIS"),old)
        self.assertEqual(dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-I'").fetchone()),task)
        self.assertEqual(self.conn.execute(
            "SELECT state FROM lanjing_manual_info_followup_requests"
        ).fetchone()[0],"complete")
        self.assertEqual(self.conn.execute(
            "SELECT state FROM lanjing_generic_prewrite_reviews WHERE "
            "customer_id='CUS-IRIS'").fetchone()[0],"closed")
        self.assertEqual(HANDOFF.reconcile_one(
            self.conn,"EML-IRIS",author=lambda *_:self.fail("duplicate AI")),
            {"action":"complete","created":False,
             "new_email_id":outcomes[-1]["new_email_id"]})

    def test_original_info_can_be_scheduled_or_sent_during_research(self):
        self._start(2)
        self._contact(1)
        self.conn.execute(
            """UPDATE email_outbox SET status='scheduled',
               approval_status='approved',approved_at='2026-11-26 11:00:00',
               scheduled_at='2026-11-26 11:02:00',
               updated_at='2026-11-26 11:02:00'
               WHERE id='EML-IRIS'""")
        self.conn.commit()
        with patch("lanjing_initial_outreach_service.approval_errors",
                   return_value=[]):
            first=HANDOFF.reconcile_one(
                self.conn,"EML-IRIS",author=self._author,today="2026-11-26")
        self.assertTrue(first["created"])
        self.conn.execute(
            """UPDATE email_outbox SET status='sent',
               sent_at='2026-11-26 11:10:00',
               smtp_message_id='<fake-info-thread@example.test>',
               updated_at='2026-11-26 11:10:00'
               WHERE id='EML-IRIS'""")
        self.conn.commit()
        self._contact(2)
        with patch("lanjing_initial_outreach_service.approval_errors",
                   return_value=[]):
            second=HANDOFF.reconcile_one(
                self.conn,"EML-IRIS",author=self._author,today="2026-11-26")
        self.assertEqual(second["action"],"complete")
        self.assertTrue(second["created"])
        self.assertEqual(self.fx.row("email_outbox","EML-IRIS")["status"],"sent")
        self.assertFalse(HANDOFF.paused_recipient(
            self.conn,"CUS-IRIS","info@fictional.example.test"))

    def test_unverified_sales_and_existing_recipient_never_spend_ai(self):
        self._start()
        self._contact(1,verified=False)
        self._contact(2,shared_sales=True)
        self._contact(3)
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,to_addr,status)
               VALUES('EML-DUP','CUS-IRIS',
                      'buyer3@fictional.example.test','sent')""")
        self.conn.commit()
        with patch("lanjing_verified_research_outreach_service._ai_first_touch_copy",
                   side_effect=AssertionError("no valid buyer")):
            waiting=HANDOFF.reconcile_one(
                self.conn,"EML-IRIS",today="2026-11-26")
            terminal=HANDOFF.reconcile_one(
                self.conn,"EML-IRIS",today="2026-12-10")
        self.assertEqual(waiting["action"],"research")
        self.assertEqual(terminal["action"],"no_contact")
        self.assertIsNone(self.fx.row("email_outbox","EML-IRIS")["review_held_at"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM lanjing_manual_info_followup_targets"
        ).fetchone()[0],0)

    def test_pause_and_parallel_modes_cannot_replace_each_other_silently(self):
        self._start()
        with self.assertRaises(Exception):
            HANDOFF.request(self.conn,IRIS,"EML-IRIS")
        self.assertFalse(HANDOFF.paused_recipient(
            self.conn,"CUS-IRIS","info@fictional.example.test"))
        self.assertIsNone(self.fx.row("email_outbox","EML-IRIS")["review_held_at"])

    def test_signed_employee_api_starts_parallel_without_holding_info(self):
        endpoint="/api/email-outbox/EML-IRIS/parallel-info-research?max_contacts=3"
        response=self.fx.request("POST",endpoint,{})
        self.assertEqual(response.status_code,200,response.text[:300])
        self.assertEqual(response.json()["mode"],"parallel")
        self.assertEqual(self.fx.row("email_outbox","EML-IRIS")["status"],
                         "awaiting_approval")
        other=self.fx.request("POST",endpoint,{},uid="usr_alex")
        self.assertEqual(other.status_code,403)


if __name__=="__main__":
    unittest.main()
