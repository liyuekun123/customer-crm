"""Offline tests: bounded AI evidence extraction and fresh-approval draft."""
import json
import sqlite3
import unittest
from unittest.mock import patch

from db import init_db
import email_bounce_contact_recovery as REC
import crm_contact_research_service as CR
import email_outbox_service as EOS
import luoke_business_context as LBC


class BounceContactRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.brand = patch.object(LBC, "PUBLIC_BRAND", "lanjing")
        self.brand.start()
        self.addCleanup(self.brand.stop)
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.addCleanup(self.conn.close)
        init_db(self.conn)
        self.conn.execute(
            "INSERT INTO customers(id,name,domain,country) VALUES ('CUS-TEST','Test Buyer','buyer.example.com','India')"
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,body_html,status,
                 approval_status,send_at_beijing,content_hash)
               VALUES('EML-TEST','CUS-TEST','info@buyer.example.com','Polymer additives',
                      'Dear Purchasing Team,\n\nWe supply polymer additives.',
                      '<p>Dear Purchasing Team</p>','sent','approved','2026-10-23 15:00','original')"""
        )
        self.conn.execute(
            """INSERT INTO email_bounces(id,imap_folder,imap_uid,recipient,match_status,
                   outbox_id,customer_id,status_code,diagnostic,bounced_at)
               VALUES('BNC-TEST','INBOX','1','info@buyer.example.com','applied',
               'EML-TEST','CUS-TEST','5.1.1','user unknown','2026-10-23 16:00')"""
        )
        self.conn.commit()

    def _record(self):
        return dict(self.conn.execute("SELECT * FROM email_bounce_contact_recovery LIMIT 1").fetchone())

    def _website(self, *args):
        return {
            "website": "https://buyer.example.com",
            "contact_research_status": "contact_found",
            "pages": [{"url":"https://buyer.example.com/contact",
                       "text":"Buying office. Email purchasing@buyer.example.com for purchasing inquiries."}],
            "contacts": [], "errors": [],
        }

    def _provider(self, *_):
        return {"candidates": [{
            "email": "purchasing@buyer.example.com", "name": "Purchasing Team",
            "job_title": "Purchasing", "source_url": "https://buyer.example.com/contact",
            "evidence_quote": "Email purchasing@buyer.example.com for purchasing inquiries.",
        }]}

    def test_routing_is_not_proof_of_unknown_mailbox(self):
        self.assertEqual(REC.bounce_type({"status_code":"5.4.14",
                "diagnostic":"Hop count exceeded - possible mail loop"}), "routing_issue")
        self.assertEqual(REC.bounce_type({"status_code":"5.1.1",
                "diagnostic":"User unknown"}), "invalid_mailbox")
        self.assertEqual(REC.bounce_type({"status_code":"5.7.1",
                "diagnostic":"Sender domain is blocklisted by Spamhaus DBL"}),
                "sender_reputation")
        self.assertEqual(REC.bounce_type({"status_code":"5.0.0",
                "diagnostic":"552 5.2.2 quota exceeded (mailbox for user is full)"}),
                "recipient_mailbox_full")
        self.assertTrue(REC.provider_quota_error(
            "Codex provider failed: You've hit your usage limit. Upgrade to Pro"))
        self.assertFalse(REC.provider_quota_error("website temporary HTTP timeout"))

    def test_personal_recovery_fails_closed_without_sender_binding(self):
        import multi_sales_email_policy as PERSONAL
        REC.seed(self.conn)
        rec=self._record()
        self.conn.execute(
            """INSERT INTO crm_users(id,username,display_name,role,status)
               VALUES('usr_iris','iris@lanjingchemical.com','Iris',
                      'sales','active')""")
        self.conn.execute(
            "UPDATE email_outbox SET sales_owner_user_id='usr_iris' "
            "WHERE id='EML-TEST'")
        with (patch.object(PERSONAL,"native_employee_drafts_enabled",
                           return_value=True),
              patch.object(PERSONAL,"ai_sender_context",return_value=None)):
            with self.assertRaisesRegex(ValueError,"sender_owner_not_verified"):
                REC._create_replacement_draft(
                    self.conn,rec,
                    {"id":"CON-FAKE","email":"purchasing@buyer.example.com"},
                    "invalid_mailbox")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_personal_recovery_rejects_other_employee_first_person_claim(self):
        import multi_sales_email_policy as PERSONAL
        import multi_sales_mailbox as MAIL
        REC.seed(self.conn)
        rec=self._record()
        self.conn.execute(
            """INSERT INTO crm_users(id,username,display_name,role,status)
               VALUES('usr_iris','iris@lanjingchemical.com','Iris',
                      'sales','active')""")
        self.conn.execute(
            "UPDATE email_outbox SET sales_owner_user_id='usr_iris' "
            "WHERE id='EML-TEST'")
        sender={"user_id":"usr_iris","sender_display_name":"Iris",
                "sender_email":"iris@lanjingchemical.com",
                "mailbox_account_id":"mail-iris","signature_hash":"sig-iris",
                "signature":{"signature_text":"Iris signature",
                             "signature_html":"<p>Iris signature</p>"}}
        def fake_copy(conn,customer,contact,*,rejection_info):
            rejection_info["sender_binding"]={
                k:sender[k] for k in
                ("user_id","mailbox_account_id","signature_hash")}
            return ("Polymer additive supply",
                    "Dear Buyer,\n\nI am Alex from Qingdao Lanjing Chemical.",
                    "ai_provider")
        with (patch.object(PERSONAL,"native_employee_drafts_enabled",
                           return_value=True),
              patch.object(PERSONAL,"ai_sender_context",return_value=sender),
              patch.object(MAIL,"bound_employee_identity_mailbox",
                           return_value={"id":"mail-iris"}),
              patch.object(REC.AIP,"provider_status",
                           return_value={"callable":True,"mode":"codex"}),
              patch.object(REC.AIP,"quota_wait_state",return_value=None),
              patch("lanjing_verified_research_outreach_service._ai_first_touch_copy",
                    side_effect=fake_copy)):
            with self.assertRaisesRegex(ValueError,"ai_claims_wrong_employee"):
                REC._create_replacement_draft(
                    self.conn,rec,
                    {"id":"CON-FAKE","email":"purchasing@buyer.example.com"},
                    "invalid_mailbox")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_evidence_must_contain_mailbox_verbatim(self):
        evidence=[{"source_url":"https://buyer.example.com/contact",
                   "excerpt":"Email purchasing@buyer.example.com for purchasing inquiries."}]
        fake = {"email":"invented@buyer.example.com",
                "source_url":"https://buyer.example.com/contact",
                "evidence_quote":"Email purchasing@buyer.example.com for purchasing inquiries."}
        self.assertIsNone(REC._allowed_candidate(fake,evidence,set(),"buyer.example.com"))
        fake["email"]="purchasing@buyer.example.com"
        with patch.object(REC.CHECK,"check",return_value={"syntax_ok":True,"result":"通过"}):
            self.assertIsNotNone(REC._allowed_candidate(fake,evidence,set(),"buyer.example.com"))
            self.assertIsNone(REC._allowed_candidate(fake,evidence,{"purchasing@buyer.example.com"},"buyer.example.com"))
            fake["source_url"]="https://attacker.example.com/contact"
            self.assertIsNone(REC._allowed_candidate(fake,evidence,set(),"buyer.example.com"))

    def test_unique_bounce_and_new_recipient_must_be_reapproved(self):
        self.assertEqual(REC.seed(self.conn)["created"],1)
        self.assertEqual(REC.seed(self.conn)["created"],0)
        before = self._record()
        self.assertEqual(before["attempts"],0)
        with patch.object(REC.CHECK,"check",return_value={"syntax_ok":True,"result":"通过"}),\
             patch.object(REC.AIP,"provider_status",return_value={"callable":True,"mode":"codex"}),\
             patch.object(REC.AIP,"MODE","codex"),\
             patch.object(REC.AIP,"current_model",return_value="synthetic"),\
             patch("lanjing_verified_research_outreach_service._ai_first_touch_copy",
                   return_value=("Polymer additive sourcing enquiry",
                     "Dear Purchasing Team, I am writing from Qingdao Lanjing "
                     "Chemical in China. Please let me know if your department "
                     "handles additive purchasing or technical evaluation.",
                     "ai_provider")):
            outcome=REC.work_once(self.conn,before,
                                  research_fn=self._website,
                                  provider_fn=self._provider)
        self.conn.commit()
        self.assertEqual(outcome["state"],"awaiting_approval",outcome)
        latest=self._record()
        self.assertEqual(latest["attempts"],1)
        new=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id=?",
                                   (latest["replacement_draft_id"],)).fetchone())
        self.assertEqual(new["to_addr"],"purchasing@buyer.example.com")
        self.assertEqual(new["status"],"awaiting_approval")
        self.assertEqual(new["ai_provider"],"codex")
        self.assertIn("Please let me know",new["body_text"])
        self.assertIsNone(new["approved_content_hash"])
        self.assertIsNone(new["smtp_message_id"])
        self.assertIsNone(new["email_mcp_msgid"])
        self.assertNotEqual(new["content_hash"],"original")
        self.assertEqual(EOS.compute_content_hash(new),new["content_hash"])
        self.assertEqual(new["attachments_json"],"[]")
        self.assertEqual(new["cc"],"")
        self.assertEqual(json.loads(new["ai_metadata_json"])["prior_email_id"],"EML-TEST")
        self.assertEqual(REC.summary(self.conn)["counts"]["awaiting_approval"],1)

    def test_smtp_routing_loop_does_not_consume_any_contact_research_budget(self):
        self.conn.execute(
            """UPDATE email_bounces SET status_code='5.4.14',
               diagnostic='Hop count exceeded - possible mail loop' WHERE id='BNC-TEST'"""
        )
        REC.seed(self.conn)
        self.assertEqual(self._record()["state"],"delivery_diagnosis_required")
        with patch.object(REC.CR,"research_customer_contacts",
                          side_effect=AssertionError("Do not research on routing error")):
            result=REC.work_once(self.conn,self._record(),provider_fn=self._provider)
        self.conn.commit()
        self.assertEqual(result["state"],"delivery_diagnosis_required")
        self.assertEqual(self._record()["attempts"],0)
        self.assertEqual(self._record()["replacement_draft_id"],None)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],1)

    def test_sender_domain_blocklist_does_not_burn_contact_research_budget(self):
        self.conn.execute("""UPDATE email_bounces SET status_code='5.7.1',
            diagnostic='550 sender domain blocklisted in Spamhaus DBL'
            WHERE id='BNC-TEST'""")
        REC.seed(self.conn)
        self.assertEqual(self._record()["state"],"delivery_diagnosis_required")
        self.assertEqual(self._record()["attempts"],0)
        summary=REC.summary(self.conn)["items"][0]
        self.assertTrue(summary["search_not_solution"])
        self.assertEqual(summary["bounce_cause"],"sender_reputation")

    def test_mailbox_full_does_not_spend_attempt_or_discard_original_email(self):
        self.conn.execute("""UPDATE email_bounces SET status_code='5.0.0',
            diagnostic='552 5.2.2 mailbox is full, quota exceeded'
            WHERE id='BNC-TEST'""")
        REC.seed(self.conn)
        row=self._record()
        self.assertEqual(row["state"],"delivery_diagnosis_required")
        self.assertEqual(row["attempts"],0)
        self.assertIsNone(row["replacement_draft_id"])
        self.assertEqual(REC.summary(self.conn)["items"][0]["bounce_cause"],
                         "recipient_mailbox_full")

    def test_hard_limit_two_not_unbounded_research(self):
        REC.seed(self.conn)
        def no_match(*args):
            return {"website":"https://buyer.example.com",
                    "contact_research_status":"no_contact_found","pages":[],"contacts":[],"errors":[]}
        first=REC.work_once(self.conn,self._record(),research_fn=no_match,provider_fn=self._provider)
        self.conn.commit()
        self.assertEqual(first["state"],"retry_due")
        self.conn.execute("UPDATE email_bounce_contact_recovery SET next_attempt_at='2020-01-01 00:00:00'")
        second=REC.work_once(self.conn,self._record(),research_fn=no_match,provider_fn=self._provider)
        self.conn.commit()
        self.assertEqual(second["state"],"exhausted")
        self.assertEqual(self._record()["attempts"],2)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],1)

    def _exhausted(self):
        REC.seed(self.conn)
        self.conn.execute(
            """UPDATE email_bounce_contact_recovery SET state='exhausted',
               attempts=2,next_attempt_at=NULL,
               last_error='no_approved_evidenced_alternative'"""
        )
        self.conn.commit()
        return self._record()

    def _add_existing(self, *, cid="CON-EXIST", address="buyer@buyer.example.com",
                      source="Agent官网研究:https://buyer.example.com/contact",
                      verified=True, official_text=True):
        self.conn.execute("""INSERT INTO contacts(
            id,customer_id,email,role,role_class,source,notes,verify_result,
            email_mx,verified_at,is_do_not_send,verify_note)
            VALUES(?, 'CUS-TEST', ?, 'Purchasing', '采购', ?, ?, ?, ?, ?, ?, ?)""",
            (cid,address,source,
             "【Agent官网联系人候选】页面摘录：Email "+address if official_text else "展会名片，任职未知",
             "通过" if verified else "待核验",
             1 if verified else None,
             "2026-10-24 10:00:00" if verified else None,
             0 if verified else 1,
             "官网来源 + 独立MX通过；仍需人工审批" if verified
             else "Agent官网研究候选；自动核验通过前禁止外发"))
        self.conn.commit()

    def test_spent_budget_reuses_verified_official_proof_no_new_ai_or_send(self):
        self._exhausted()
        self._add_existing()
        before=REC.summary(self.conn)["items"][0]["recovery_plan"]
        self.assertEqual(before["state"],"contact_review_required")
        self.assertEqual(before["contact_ids"],["CON-EXIST"])
        with patch.object(REC.AIP,"extract_bounce_contacts",
                          side_effect=AssertionError("No AI budget reset")), \
             patch.object(REC.CR,"research_customer_contacts",
                          side_effect=AssertionError("No website research")):
            result=REC.reconcile_exhausted_evidence(self.conn)
            repeated=REC.reconcile_exhausted_evidence(self.conn)
        self.conn.commit()
        self.assertEqual(result["changed"][0]["state"],"contact_review_required")
        self.assertEqual(repeated["changed"],[])
        self.assertEqual(self._record()["attempts"],2)
        self.assertIsNone(self._record()["replacement_draft_id"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)
        self.assertEqual(self.conn.execute(
            """SELECT COUNT(*) FROM change_log WHERE
               entity='email_bounce_contact_recovery'
               AND field='post_exhaustion_evidence_route'""").fetchone()[0],1)

    def test_spent_budget_reclassifies_when_independent_evidence_arrives(self):
        self._exhausted()
        first=REC.reconcile_exhausted_evidence(self.conn)
        self.assertEqual(first["changed"][0]["state"],"awaiting_new_evidence")
        self._add_existing(verified=False)
        second=REC.reconcile_exhausted_evidence(self.conn)
        self.assertEqual(second["changed"][0]["state"],"official_candidate_verification")
        self.assertEqual(self._record()["attempts"],2)
        self.assertEqual(self._record()["last_error"],"no_approved_evidenced_alternative")
        self.assertEqual(self.conn.execute("SELECT is_do_not_send FROM contacts"
                                           " WHERE id='CON-EXIST'").fetchone()[0],1)
        # Do not permit an external template designer email to become a
        # verified company recipient merely because it appears in a footer.
        self.conn.execute("UPDATE contacts SET email='admin@unrelated.example' WHERE id='CON-EXIST'")
        self.conn.commit()
        third=REC.reconcile_exhausted_evidence(self.conn)
        self.assertEqual(third["changed"][0]["state"],"awaiting_new_evidence")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_historical_mx_verified_contact_requires_current_official_source(self):
        self._exhausted()
        self._add_existing(source="LUOKE_SAVED_CONTACT:CON-0001",official_text=False)
        plan=REC.evidence_recovery_plan(self.conn,self._record())
        self.assertEqual(plan["state"],"historical_contact_review")
        self.assertFalse(plan["send_authorized"])
        REC.reconcile_exhausted_evidence(self.conn)
        self.assertIsNone(self._record()["replacement_draft_id"])

    def test_non_address_failure_reclassified_without_resending(self):
        self._exhausted()
        self.conn.execute("""UPDATE email_bounces SET diagnostic=
            '550 5.7.1 sender domain blocklisted by Spamhaus'
            WHERE id='BNC-TEST'""")
        before=self._record()
        result=REC.reconcile_exhausted_evidence(self.conn)
        after=self._record()
        self.assertEqual(result["changed"][0]["state"],"delivery_diagnosis_required")
        self.assertEqual(after["attempts"],before["attempts"])
        self.assertEqual(after["old_email"],before["old_email"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_newer_outreach_prevents_spent_budget_recovery(self):
        self._exhausted()
        self._add_existing()
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,to_addr,status,created_at)
               VALUES('EML-LATER','CUS-TEST','someone@buyer.example.com',
                 'awaiting_approval','2026-11-04 16:00:00')"""
        )
        plan=REC.evidence_recovery_plan(self.conn,self._record())
        self.assertEqual(plan["state"],"recovery_blocked")
        self.assertEqual(plan["blocker"],"customer_has_newer_outreach")
        self.assertFalse(plan["send_authorized"])

    def test_operator_can_queue_previously_verified_official_contact_once(self):
        self._exhausted()
        self._add_existing()
        rec=self._record()
        queued=REC.queue_reviewed_contact_draft(
            self.conn,rec["id"],"CON-EXIST")
        self.conn.commit()
        self.assertEqual(queued["state"],"draft_preparation_queued")
        self.assertFalse(queued["sent"])
        self.assertEqual(self._record()["attempts"],2)
        self.assertIsNone(self._record()["replacement_draft_id"])
        with self.assertRaises(ValueError):
            REC.queue_reviewed_contact_draft(self.conn,rec["id"],"CON-EXIST")
        with patch.object(REC.CHECK,"check",return_value={
                "syntax_ok":True,"result":"通过"}),\
             patch.object(REC.AIP,"provider_status",return_value={
                 "callable":True,"mode":"codex"}),\
             patch.object(REC.AIP,"MODE","codex"),\
             patch.object(REC.AIP,"current_model",return_value="synthetic"),\
             patch("lanjing_verified_research_outreach_service._ai_first_touch_copy",
                   return_value=("Antioxidant supply",
                   "Dear Purchasing Team, We supply additives and can provide"
                   " TDS. Please direct me to the procurement department.",
                   "ai_provider")):
            result=REC.prepare_queued_review_draft(self.conn,self._record())
        self.conn.commit()
        self.assertEqual(result["state"],"awaiting_approval",result)
        self.assertFalse(result["sent"])
        self.assertEqual(self._record()["attempts"],2)
        self.assertEqual(self._record()["replacement_draft_id"],result["draft_id"])
        draft=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",(result["draft_id"],)
        ).fetchone())
        self.assertEqual(draft["to_addr"],"buyer@buyer.example.com")
        self.assertEqual(draft["status"],"awaiting_approval")
        self.assertEqual(draft["approval_status"],"awaiting_approval")
        self.assertIsNone(draft["approved_content_hash"])
        self.assertIsNone(draft["smtp_message_id"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],2)

    def test_expired_record_cannot_queue_unverified_or_unrelated_contacts(self):
        self._exhausted()
        self._add_existing(verified=False)
        rec=self._record()
        with self.assertRaisesRegex(ValueError,"联系人官网原文/MX/禁发条件不满足"):
            REC.queue_reviewed_contact_draft(self.conn,rec["id"],"CON-EXIST")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_failed_draft_provider_is_terminal_no_resend_or_extra_search(self):
        self._exhausted()
        self._add_existing()
        rec=self._record()
        REC.queue_reviewed_contact_draft(self.conn,rec["id"],"CON-EXIST")
        self.conn.commit()
        with patch.object(REC.CHECK,"check",return_value={
                "syntax_ok":True,"result":"通过"}),\
             patch.object(REC,"_create_replacement_draft",
                          side_effect=RuntimeError("ambiguous provider outcome")):
            result=REC.prepare_queued_review_draft(self.conn,self._record())
        self.assertEqual(result["state"],"draft_preparation_failed")
        self.assertEqual(self._record()["state"],"draft_preparation_failed")
        self.assertEqual(self._record()["attempts"],2)
        self.assertIsNone(self._record()["replacement_draft_id"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_recovery_state_tracks_actual_linked_mail_sent_not_stale_approval(self):
        REC.seed(self.conn)
        self.conn.execute("""INSERT INTO email_outbox(
            id,customer_id,to_addr,status,approval_status,created_at)
            VALUES('EML-REPLACEMENT','CUS-TEST','buyer@buyer.example.com',
              'awaiting_approval','awaiting_approval','2026-11-04 10:00:00')""")
        self.conn.execute("""UPDATE email_bounce_contact_recovery
            SET state='awaiting_approval',attempts=1,
                replacement_draft_id='EML-REPLACEMENT'""")
        self.conn.commit()
        current=REC.summary(self.conn)["items"][0]
        self.assertEqual(current["state"],"awaiting_approval")
        self.conn.execute("""UPDATE email_outbox
            SET status='sent',approval_status='approved',
                sent_at='2026-11-04 11:00:00'
            WHERE id='EML-REPLACEMENT'""")
        projected=REC.summary(self.conn)["items"][0]
        self.assertEqual(projected["stored_state"],"awaiting_approval")
        self.assertEqual(projected["state"],"completed_sent")
        self.assertTrue(projected["recovery_plan"]["research_attempts_unchanged"])
        reconciled=REC.reconcile_replacement_delivery(self.conn)
        self.conn.commit()
        self.assertEqual(reconciled["changed"][0]["state"],"completed_sent")
        self.assertEqual(self._record()["state"],"completed_sent")
        self.assertEqual(self._record()["attempts"],1)
        self.assertEqual(self._record()["replacement_draft_id"],"EML-REPLACEMENT")
        self.assertEqual(REC.reconcile_replacement_delivery(self.conn)["changed"],[])
        self.assertEqual(self.conn.execute(
            """SELECT COUNT(*) FROM change_log
               WHERE field='linked_outbox_status_sync'""").fetchone()[0],1)

    def test_unconfirmed_sent_record_never_claims_delivery(self):
        REC.seed(self.conn)
        self.conn.execute("""UPDATE email_bounce_contact_recovery
            SET state='awaiting_approval',attempts=1,
                replacement_draft_id='EML-TEST'""")
        self.conn.commit()
        # The linked record says sent but has no sent_at; this is not
        # sufficient proof to label a recipient delivery complete.
        projection=REC.summary(self.conn)["items"][0]
        self.assertEqual(projection["state"],"draft_delivery_attention")
        self.assertFalse(projection["recovery_plan"]["send_authorized"])

    def test_exhausted_invalid_mailbox_closes_case_not_unapproved_customer(self):
        self._exhausted()
        first=REC.finalize_exhausted_recoveries(self.conn)
        self.conn.commit()
        self.assertEqual(first["outcomes"][0]["state"],"closed_no_channel")
        self.assertEqual(self._record()["attempts"],2)
        self.assertIsNone(self._record()["next_attempt_at"])
        customer=dict(self.conn.execute(
            "SELECT status,stop_reason,stop_note FROM customers WHERE id='CUS-TEST'"
        ).fetchone())
        self.assertNotEqual(customer["status"],"不再开发")
        self.assertIsNone(customer["stop_reason"])
        final=REC.summary(self.conn)
        self.assertEqual(final["active_count"],0)
        self.assertEqual(final["closed_count"],1)
        self.assertFalse(final["items"][0]["recovery_plan"]["customer_stopped"])
        recommendation=final["items"][0]["evidence"]["final_disposition"]["customer_stop_recommendation"]
        self.assertEqual(recommendation["reason"],"联系人无效")
        self.assertTrue(recommendation["approval_required"])
        self.assertEqual(REC.finalize_exhausted_recoveries(self.conn)["outcomes"],[])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_exhausted_case_closes_but_cannot_stop_customer_with_an_open_task(self):
        self._exhausted()
        self.conn.execute("""INSERT INTO tasks(id,customer_id,status,action)
            VALUES('TSK-OPEN','CUS-TEST','open','Follow up existing customer')""")
        result=REC.finalize_exhausted_recoveries(self.conn)
        self.assertEqual(result["outcomes"][0]["state"],"closed_no_channel")
        self.assertNotEqual(self.conn.execute(
            "SELECT status FROM customers WHERE id='CUS-TEST'").fetchone()[0],
                            "不再开发")
        self.assertFalse(REC.summary(self.conn)["items"][0]["recovery_plan"]["customer_stopped"])

    def test_exhausted_official_contact_automatically_queues_one_unsent_draft(self):
        self._exhausted()
        self._add_existing()
        with patch.object(REC.AIP,"provider_status",
                          side_effect=AssertionError("No Provider at routing")),\
             patch.object(REC.CR,"research_customer_contacts",
                          side_effect=AssertionError("No more research")):
            result=REC.finalize_exhausted_recoveries(self.conn)
        self.conn.commit()
        self.assertEqual(result["outcomes"][0]["state"],"draft_preparation_queued")
        self.assertEqual(self._record()["recovered_contact_id"],"CON-EXIST")
        self.assertEqual(self._record()["attempts"],2)
        self.assertIsNone(self._record()["replacement_draft_id"])
        self.assertEqual(REC.finalize_exhausted_recoveries(self.conn)["outcomes"],[])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_existing_sent_alternative_closes_recovery_without_duplicate(self):
        self._exhausted()
        self._add_existing()
        self.conn.execute("""INSERT INTO email_outbox(id,customer_id,to_addr,
            status,created_at,sent_at)
            VALUES('EML-ALT','CUS-TEST','buyer@buyer.example.com',
            'sent','2026-10-23 08:00:00','2026-10-23 08:02:00')""")
        result=REC.finalize_exhausted_recoveries(self.conn)
        self.conn.commit()
        self.assertEqual(result["outcomes"][0]["state"],"closed_already_contacted")
        self.assertEqual(self._record()["attempts"],2)
        self.assertIsNone(self._record()["replacement_draft_id"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],2)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM customers WHERE id='CUS-TEST'").fetchone()[0],None)

    def test_non_address_failure_closes_without_devaluing_customer(self):
        self.conn.execute("""UPDATE email_bounces SET status_code='5.7.1',
            diagnostic='Spamhaus DBL blocklisted sender' WHERE id='BNC-TEST'""")
        REC.seed(self.conn)
        REC.reconcile_exhausted_evidence(self.conn)
        outcome=REC.finalize_exhausted_recoveries(self.conn)
        self.conn.commit()
        self.assertEqual(outcome["outcomes"][0]["state"],"closed_delivery_issue")
        self.assertEqual(self._record()["attempts"],0)
        customer=self.conn.execute(
            "SELECT status,stop_reason FROM customers WHERE id='CUS-TEST'"
        ).fetchone()
        self.assertNotEqual(customer["status"],"不再开发")
        self.assertIsNone(customer["stop_reason"])
        self.assertIn("黑名单",self._record()["last_error"])

    def test_historical_unverified_contact_is_not_automatically_emailed(self):
        self._exhausted()
        self._add_existing(source="LUOKE_SAVED_CONTACT:CON-TEST",
                           official_text=False)
        result=REC.finalize_exhausted_recoveries(self.conn)
        self.assertEqual(result["outcomes"][0]["state"],"closed_unverified_contact")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM customers WHERE id='CUS-TEST'").fetchone()[0],None)

    def test_typed_quota_wait_preserves_original_research_attempt(self):
        REC.seed(self.conn)
        prior=dict(self._record())
        def bad_provider(_):
            raise REC.AIP.ProviderQuotaError("provider_quota_wait")
        with patch.object(REC.CR,"research_customer_contacts",return_value={
             "ok":True,"official_evidence":[{"source_url":"https://buyer.example.com/contact",
             "excerpt":"Email purchasing@buyer.example.com for procurement"}]}):
            result=REC.work_once(self.conn,prior,provider_fn=bad_provider)
        self.conn.commit()
        self.assertEqual(result["state"],"provider_quota_wait")
        self.assertFalse(result["attempt_consumed"])
        for key in ("state","attempts","next_attempt_at","last_attempt_at"):
            self.assertEqual(self._record()[key],prior[key])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_quota_pauses_all_candidates_without_resetting_attempts(self):
        REC.seed(self.conn)
        def bad_provider(_):
            raise RuntimeError("You've hit your usage limit. Upgrade to Pro")
        with patch.object(REC.CR,"research_customer_contacts",return_value={
             "ok": True,"official_evidence":[{"source_url":"https://buyer.example.com/contact",
             "excerpt":"Email purchasing@buyer.example.com for procurement"}]}):
            result=REC.work_once(self.conn,self._record(),provider_fn=bad_provider)
        self.conn.commit()
        self.assertEqual(result["state"],"provider_paused")
        self.assertEqual(self._record()["attempts"],1)
        self.assertIsNone(self._record()["next_attempt_at"])
        self.assertEqual(REC.resume_after_provider_recovery(self.conn)["attempts_reset"],False)
        self.assertEqual(self._record()["state"],"retry_due")
        self.assertEqual(self._record()["attempts"],1)


if __name__ == "__main__":
    unittest.main()
