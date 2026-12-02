import sqlite3
import unittest
from datetime import date
from unittest import mock

import db
import lanjing_generic_recipient_review as REVIEW
import email_outbox_service as EOS


class GenericMailboxReviewTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        db.init_db(self.conn)
        self.conn.execute(
            "INSERT INTO customers(id,name,country) VALUES "
            "('CUS-SYN-R','Synthetic Review Polymer','Fictionland')")

    def tearDown(self):
        self.conn.close()

    def add_contact(self, identifier, email, name=None, role=None,
                    verified=True):
        self.conn.execute(
            """INSERT INTO contacts
               (id,customer_id,email,name,role,verify_result,email_mx,
                verified_at,is_do_not_send)
               VALUES (?,?,?,?,?,?,?,?,0)""",
            (identifier,"CUS-SYN-R",email,name,role,
             "通过" if verified else "待核验",
             1 if verified else None,
             "2026-11-22" if verified else None))

    def check(self, email, when=date(2026, 11, 23), attempts=0, thread=False):
        return REVIEW.evaluate(
            self.conn,"CUS-SYN-R",email,today=when,
            created_at="2026-11-23 10:00:00",
            research_attempts=attempts,preserve_thread=thread)

    def test_named_verified_is_proposed_not_automatically_emailed(self):
        self.add_contact("CON-SYN-1","purchasing@polymer.example",
                         "A. Buyer","Procurement")
        result=self.check("info@polymer.example")
        self.assertEqual(result["decision"],"review_named_replacement")
        self.assertEqual(result["contact_id"],"CON-SYN-1")

    def test_sales_prefers_verified_info_not_an_unverified_person(self):
        self.add_contact("CON-SYN-1","info@polymer.example")
        self.add_contact("CON-SYN-2","contact-person@polymer.example",
                         "Person","R&D",verified=False)
        result=self.check("sales@polymer.example")
        self.assertEqual(result["decision"],"review_info_replacement")

    def test_product_sales_inquiries_with_mx_remains_sales_not_procurement(self):
        self.add_contact("CON-SYN-SALES","poinquiry@polymer.example",
                         None,"Sales",verified=True)
        self.conn.execute("""UPDATE contacts SET
                notes='Product Sales Inquiries for polypropylene',
                email_type='general'
                WHERE id='CON-SYN-SALES'""")
        self.add_contact("CON-SYN-INFO","info@polymer.example")
        result=self.check("poinquiry@polymer.example")
        self.assertEqual(result["kind"],"sales")
        self.assertEqual(result["decision"],"review_info_replacement")
        self.assertEqual(result["contact_id"],"CON-SYN-INFO")

    def test_existing_sent_info_is_not_new_cold_replacement(self):
        self.add_contact("CON-SYN-INFO","info@polymer.example")
        self.conn.execute(
            """INSERT INTO email_outbox(
               id,customer_id,to_addr,status,approval_status,
               sent_at,created_at,updated_at)
               VALUES ('EML-SYN-SENT','CUS-SYN-R','info@polymer.example',
                       'sent','approved','2026-11-22 10:00:00',
                       '2026-11-22','2026-11-22')""")
        self.assertEqual(self.check("sales@polymer.example")["decision"],
                         "bounded_contact_research")
        self.assertEqual(
            self.check("sales@polymer.example",when=date(2026,11,26))["decision"],
            "sales_referral_prohibited")

    def test_fresh_first_party_named_buyer_enters_replacement_review(self):
        import lanjing_procurement_contact_research_service as PROCUREMENT
        self.conn.execute(
            "UPDATE customers SET domain='polymer-demo.com' WHERE id='CUS-SYN-R'")
        self.add_review_draft(recipient="sales@polymer.example")
        REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,role_class,
               email,source,verify_result,verify_note,notes,is_do_not_send)
               VALUES('CON-SYN-NEW','CUS-SYN-R','Alice Brown',
                      'Procurement Manager','采购','alice@polymer-demo.com',
                      ?,'待核验','external_agent_unverified_needs_research',
                      '证据等级：已读取源页面',0)""",
            (PROCUREMENT.SOURCE_PREFIX+"https://polymer-demo.com/team",))
        seen=[]
        verified=PROCUREMENT.verify_pending_named_for_generic_review(
            self.conn,limit=2,
            fetch_fn=lambda url,company:(
                seen.append(url) or
                "Alice Brown Procurement Manager alice@polymer-demo.com. "
                "The official team directory of Synthetic Review Polymer "
                "lists these contacts."),
            check_fn=lambda email,check_mx=True:{
                "result":"通过","mx_status":"ok"})
        self.assertEqual(verified["verified"],1)
        self.assertEqual(seen,["https://polymer-demo.com/team"])
        fresh=self.conn.execute(
            "SELECT * FROM contacts WHERE id='CON-SYN-NEW'").fetchone()
        self.assertTrue(REVIEW._confirmed_current_named(dict(fresh)))
        result=REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.assertEqual(result["replacement_ready"][0]["contact_id"],
                         "CON-SYN-NEW")

    def test_unverified_named_evidence_does_not_immediately_replace_info(self):
        self.add_contact("CON-SYN-2","person@polymer.example",
                         "Someone","Technical",verified=False)
        result=self.check("info@polymer.example")
        self.assertEqual(result["decision"],"bounded_contact_research")
        self.assertTrue(result["known_unverified"])

    def test_three_business_days_requires_completed_research(self):
        result=self.check("info@polymer.example",when=date(2026,11,26))
        self.assertEqual(result["decision"],"bounded_contact_research")
        self.assertFalse(result["finished"])
        result=self.check("info@polymer.example",when=date(2026,11,26),attempts=1)
        self.assertEqual(result["decision"],"keep_info_fallback")
        self.assertTrue(result["finished"])

    def test_two_real_attempts_ends_even_before_deadline(self):
        result=self.check("sales@polymer.example",attempts=2)
        self.assertEqual(result["decision"],"sales_referral_prohibited")

    def test_repeated_scan_does_not_count_as_research(self):
        first=self.check("info@polymer.example")
        second=self.check("info@polymer.example")
        self.assertEqual(first["attempts"],0)
        self.assertEqual(first,second)

    def test_sent_thread_never_retargets(self):
        self.add_contact("CON-SYN-1","buyer@polymer.example","Buyer","Purchasing")
        # An outbound SENT parent preserves historical bytes, not eligibility
        # for another unsolicited development email.
        self.assertEqual(self.check("sales@polymer.example",thread=True)["decision"],
                         "sales_referral_prohibited")

    def test_native_info_prewrite_blocks_ai_until_research_window_finishes(self):
        import multi_sales_email_policy as SENDER
        self.add_contact("CON-INFO","info@polymer.example",verified=True)
        with mock.patch.object(SENDER,"native_employee_drafts_enabled",
                               return_value=True):
            first=REVIEW.before_new_cold_draft(
                self.conn,"CUS-SYN-R","info@polymer.example",
                today=date(2026,11,23))
            second=REVIEW.before_new_cold_draft(
                self.conn,"CUS-SYN-R","info@polymer.example",
                today=date(2026,11,24))
            self.assertFalse(first["allowed"])
            self.assertFalse(second["allowed"])
            self.assertEqual(first["decision"],"prewrite_contact_research")
            self.assertFalse(first["provider_called"])
            self.assertEqual(self.conn.execute(
                "SELECT COUNT(*) FROM lanjing_generic_prewrite_reviews"
            ).fetchone()[0],1)
            self.assertEqual(self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            blocked=REVIEW.before_new_cold_draft(
                self.conn,"CUS-SYN-R","info@polymer.example",today=date(2026,11,26))
            self.assertFalse(blocked["allowed"])
            with (mock.patch.object(REVIEW,"_completed_ai_research_count",return_value=1),
                  mock.patch.object(REVIEW,"_procurement_state",return_value=(1,"done_no_buyer"))):
                allowed=REVIEW.before_new_cold_draft(
                    self.conn,"CUS-SYN-R","info@polymer.example",today=date(2026,11,26))
            self.assertTrue(allowed["allowed"])
            self.assertEqual(allowed["decision"],"keep_info_fallback")
            self.assertTrue(allowed["human_approval_required"])
            self.assertEqual(self.conn.execute(
                "SELECT state FROM lanjing_generic_prewrite_reviews"
            ).fetchone()[0],"fallback_ready")

    def test_native_prewrite_research_is_schedulable_without_email(self):
        import multi_sales_email_policy as SENDER
        import lanjing_procurement_contact_research_service as PROCUREMENT
        self.conn.execute(
            "UPDATE customers SET domain='polymer.example',status='待开发',"
            "excluded=0 WHERE id='CUS-SYN-R'")
        self.add_contact("CON-INFO","info@polymer.example",verified=True)
        with mock.patch.object(SENDER,"native_employee_drafts_enabled",
                               return_value=True):
            blocked=REVIEW.before_new_cold_draft(
                self.conn,"CUS-SYN-R","info@polymer.example",
                today=date(2026,11,23))
        self.assertFalse(blocked["allowed"])
        selected=PROCUREMENT._next_customer(
            self.conn,"2026-11-23 09:00:00")
        self.assertIsNotNone(selected)
        self.assertEqual(selected["id"],"CUS-SYN-R")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_completed_prewrite_fallback_is_not_held_again_after_ai_draft(self):
        import multi_sales_email_policy as SENDER
        self.add_contact("CON-INFO","info@polymer.example",verified=True)
        with mock.patch.object(SENDER,"native_employee_drafts_enabled",
                               return_value=True):
            REVIEW.before_new_cold_draft(
                self.conn,"CUS-SYN-R","info@polymer.example",
                today=date(2026,11,23))
            with (mock.patch.object(REVIEW,"_completed_ai_research_count",return_value=1),
                  mock.patch.object(REVIEW,"_procurement_state",return_value=(1,"done_no_buyer"))):
                ready=REVIEW.before_new_cold_draft(
                    self.conn,"CUS-SYN-R","info@polymer.example",today=date(2026,11,26))
        self.assertTrue(ready["allowed"])
        self.add_review_draft(recipient="info@polymer.example")
        before=self.conn.execute(
            "SELECT review_held_at FROM email_outbox WHERE id='EML-SYN-R'"
        ).fetchone()[0]
        scan=REVIEW.reconcile_pending(self.conn,today=date(2026,11,26))
        self.assertIn("EML-SYN-R",scan["protected"])
        self.assertEqual(scan["held"],[])
        self.assertIsNone(before)
        self.assertIsNone(self.conn.execute(
            "SELECT review_held_at FROM email_outbox WHERE id='EML-SYN-R'"
        ).fetchone()[0])

    def test_stale_sales_title_does_not_override_info(self):
        self.add_contact("CON-SYN-1","sales@polymer.example","Head Buyer","Procurement")
        self.add_contact("CON-SYN-2","info@polymer.example")
        result=REVIEW.before_new_cold_draft(self.conn,"CUS-SYN-R",
                                             "sales@polymer.example")
        self.assertFalse(result["allowed"])
        self.assertEqual(result["decision"],"sales_referral_prohibited")

    def test_product_sales_cannot_start_cold_development_even_after_deadline(self):
        """Official MX is not permission to cold-email provider's sales desk."""
        self.add_contact("CON-SALES-SYN","poinquiry@polymer.example",
                         None,"Sales",verified=True)
        self.conn.execute("""UPDATE contacts SET email_type='general',
             notes='Product Sales Inquiries',is_primary=1
             WHERE id='CON-SALES-SYN'""")
        for address in ("sales@polymer.example","export@polymer.example",
                        "poinquiry@polymer.example"):
            result=REVIEW.before_new_cold_draft(
                self.conn,"CUS-SYN-R",address)
            self.assertFalse(result["allowed"],address)
            self.assertEqual(result["decision"],"sales_referral_prohibited")
        result=self.check("poinquiry@polymer.example",
                          when=date(2026,12,3),attempts=2)
        self.assertEqual(result["decision"],"sales_referral_prohibited")
        self.assertEqual(self.check("poinquiry@polymer.example",thread=True)[
            "decision"],"sales_referral_prohibited")

    def test_sales_review_never_releases_after_research_deadline(self):
        self.add_review_draft(recipient="sales@polymer.example")
        initial=REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.assertEqual(initial["held"],["EML-SYN-R"])
        original=self.conn.execute("SELECT review_held_at FROM email_outbox"
                                   ).fetchone()[0]
        self.assertTrue(original)
        expired=REVIEW.reconcile_pending(self.conn,today=date(2026,11,26))
        self.assertEqual(expired["released"],[])
        self.assertEqual(expired["held"],["EML-SYN-R"])
        self.assertEqual(self.conn.execute(
            "SELECT review_held_at FROM email_outbox").fetchone()[0],original)
        self.assertEqual(self.conn.execute(
            "SELECT state FROM lanjing_generic_draft_reviews").fetchone()[0],
            "waiting_qualified_contact")
        second=REVIEW.reconcile_pending(self.conn,today=date(2026,11,27))
        self.assertEqual(second["released"],[])
        self.assertEqual(second["held"],["EML-SYN-R"])

    def test_old_worker_released_sales_as_false_human_resume_gets_reheld(self):
        """Regression: EML-0405-shaped ledger must not claim a human resumed."""
        import services as SV
        self.add_review_draft(recipient="sales@polymer.example")
        first=REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.assertEqual(first["held"],["EML-SYN-R"])
        original=self.conn.execute(
            "SELECT review_held_at FROM email_outbox WHERE id='EML-SYN-R'"
        ).fetchone()[0]
        self.conn.execute(
            """UPDATE lanjing_generic_draft_reviews SET
               state='released',reason='human_manual_resume',
               research_attempts=2 WHERE email_id='EML-SYN-R'""")
        self.conn.execute("""UPDATE email_outbox SET review_held_at=NULL
                             WHERE id='EML-SYN-R'""")
        SV.log_change(self.conn,"email_outbox","EML-SYN-R",
                      "review_held_at",original,None,
                      actor="lanjing_generic_review_worker",
                      reason="旧版员工复核的错误恢复：非人工")
        self.conn.commit()
        fixed=REVIEW.reconcile_pending(self.conn,today=date(2026,11,24))
        self.assertEqual(fixed["released"],[])
        self.assertEqual(fixed["held"],["EML-SYN-R"])
        current=self.conn.execute(
            """SELECT e.review_held_at,r.held_at,r.state,r.reason
               FROM email_outbox e JOIN lanjing_generic_draft_reviews r
               ON r.email_id=e.id WHERE e.id='EML-SYN-R'""").fetchone()
        self.assertTrue(current["review_held_at"])
        self.assertEqual(current["review_held_at"],current["held_at"])
        self.assertEqual(current["state"],"waiting_qualified_contact")
        self.assertEqual(current["reason"],"sales_referral_prohibited")
        again=REVIEW.reconcile_pending(self.conn,today=date(2026,11,24))
        self.assertEqual(again["released"],[])
        self.assertEqual(again["held"],["EML-SYN-R"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_genuine_manual_resume_is_not_overwritten_by_review_worker(self):
        """Audit actor is authoritative: preserve real owner's intervention."""
        import services as SV
        self.add_review_draft(recipient="sales@polymer.example")
        REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        original=self.conn.execute(
            "SELECT review_held_at FROM email_outbox").fetchone()[0]
        self.conn.execute("UPDATE email_outbox SET review_held_at=NULL")
        SV.log_change(self.conn,"email_outbox","EML-SYN-R","review_held_at",
                      original,None,actor="usr_alex",
                      reason="Human explicitly released this review")
        result=REVIEW.reconcile_pending(self.conn,today=date(2026,11,24))
        self.assertEqual(result["protected"],["EML-SYN-R"])
        self.assertIsNone(self.conn.execute(
            "SELECT review_held_at FROM email_outbox").fetchone()[0])
        # The separate approval and dispatch gate still refuses an
        # autonomous first-touch to a sales desk.

    def test_sales_hold_immediate_without_research_deadline(self):
        self.add_review_draft(recipient="sales@polymer.example")
        outcome=REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.assertEqual(outcome["held"],["EML-SYN-R"])
        self.assertEqual(outcome["released"],[])
        row=self.conn.execute(
            "SELECT state,reason FROM lanjing_generic_draft_reviews").fetchone()
        self.assertEqual(tuple(row),
                         ("waiting_qualified_contact","sales_referral_prohibited"))

    def add_review_draft(self, eid="EML-SYN-R", recipient="info@polymer.example",
                         threaded=False):
        self.conn.execute(
            """INSERT INTO tasks
               (id,customer_id,action,due_date,kind,priority,status,task_type)
               VALUES ('TSK-SYN-R','CUS-SYN-R','Synthetic approval',
                       '2026-11-23 09:00:00','waiting','B','open','first_touch')""")
        base={"to_addr":recipient,"cc":"","subject":"Polymer additive supply",
              "body_text":"Hello synthetic team,\n\nWe can supply polymer additives.",
              "body_html":"<p>Hello synthetic team</p>",
              "attachments_json":"[]","send_at_beijing":None}
        content_hash=EOS.compute_content_hash(base)
        self.conn.execute(
            """INSERT INTO email_outbox
               (id,customer_id,task_id,to_addr,cc,subject,body_text,body_html,
                attachments_json,content_hash,status,approval_status,
                references_json,in_reply_to,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,'awaiting_approval',
                       'awaiting_approval',?,?,?,?)""",
            (eid,"CUS-SYN-R","TSK-SYN-R",base["to_addr"],base["cc"],
             base["subject"],base["body_text"],base["body_html"],
             base["attachments_json"],content_hash,
             "[\"<sent-synthetic@polymer.example>\"]" if threaded else "[]",
             "<sent-synthetic@polymer.example>" if threaded else None,
             "2026-11-23 09:00:00","2026-11-23 09:00:00"))
        self.conn.commit()

    def test_hold_and_rewrite_on_workday_deadline_is_idempotent(self):
        self.add_contact("CON-INFO","info@polymer.example")
        self.add_review_draft()
        first=REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.assertEqual(first["held"],["EML-SYN-R"])
        held=self.conn.execute("SELECT review_held_at FROM email_outbox").fetchone()[0]
        blocked=REVIEW.reconcile_pending(self.conn,today=date(2026,11,26))
        self.assertEqual(blocked["released"],[])
        self.assertEqual(blocked["replacement_ready"],[])
        with (mock.patch.object(REVIEW,"_completed_ai_research_count",return_value=1),
              mock.patch.object(REVIEW,"_procurement_state",return_value=(1,"done_no_buyer"))):
            for _ in range(2):
                last=REVIEW.reconcile_pending(self.conn,today=date(2026,11,26))
                self.assertEqual(last["released"],[])
                self.assertEqual(last["replacement_ready"][0]["contact_id"],"CON-INFO")
        record=self.conn.execute("SELECT status,review_held_at,body_text FROM email_outbox").fetchone()
        self.assertEqual(record["status"],"awaiting_approval")
        self.assertEqual(record["review_held_at"],held)
        self.assertIn("synthetic",record["body_text"])

    def test_fallback_real_draft_engine_capacity_and_atomic_swap(self):
        self.add_contact("CON-INFO","info@polymer.example")
        self.add_review_draft()
        sender={"user_id":"usr_alex","mailbox_account_id":"mail-syn",
                "signature_hash":"synthetic-signature",
                "sender_email":"alex@lanjingchemical.com","sender_display_name":"Alex Li"}
        with (mock.patch.object(REVIEW,"_completed_ai_research_count",return_value=1),
              mock.patch.object(REVIEW,"_procurement_state",return_value=(1,"done_no_buyer")),
              mock.patch("multi_sales_email_policy.ai_sender_context",return_value=sender),
              mock.patch("multi_sales_email_policy.native_employee_drafts_enabled",return_value=False),
              mock.patch("customer_lifecycle_service.automatic_outreach_guard",return_value={"allowed":True}),
              mock.patch("agent_work_service._safe_send_time",return_value={"send_at_beijing":"2026-11-30 16:00"}),
              mock.patch("email_ai_provider.provider_status",return_value={"mode":"codex","effective_model":"synthetic"})):
            REVIEW.reconcile_pending(self.conn,today=date(2026,11,26))
            author=mock.Mock(return_value=("Antioxidant supply | Qingdao Lanjing Chemical",
                    "Hello Polymer team,\n\nWe supply polymer antioxidants from China and can provide technical documentation. Could you forward this to your purchasing team?\n\nBest regards,\nAlex Li","ai_provider"))
            with mock.patch("approval_budget_service.check",return_value={"allowed":False,"block_reason":"email_pending_approval_cap"}):
                blocked=REVIEW.replace_one(self.conn,"EML-SYN-R",day=date(2026,11,26),author=author)
            self.assertFalse(blocked["created"])
            author.assert_not_called()
            with mock.patch("quickemailverification_service.gate",return_value={
                    "allowed":False,"reason":"qev_uncertain","risk_reason":"exact_address_evidence_missing"}):
                q=REVIEW.replace_one(self.conn,"EML-SYN-R",day=date(2026,11,26),author=author)
            self.assertEqual(q["reason"],"qev_uncertain")
            self.assertFalse(q["provider_called"])
            self.assertEqual(self.conn.execute("SELECT generation_attempts FROM lanjing_generic_draft_reviews").fetchone()[0],0)
            author.assert_not_called()
            with mock.patch("prospect_procurement_first_v3.admission",return_value={
                    "allowed":False,"reason":"procurement_first:coverage_or_contact_review"}):
                dep=REVIEW.replace_one(self.conn,"EML-SYN-R",day=date(2026,11,26),author=author)
            self.assertFalse(dep["provider_called"])
            self.assertEqual(self.conn.execute("SELECT generation_attempts FROM lanjing_generic_draft_reviews").fetchone()[0],0)
            author.assert_not_called()
            import approval_budget_service as BUDGET
            with mock.patch.object(BUDGET,"require_slot",side_effect=BUDGET.ApprovalBudgetExceeded("email",{"block_reason":"email_pending_approval_cap"})):
                lost_slot=REVIEW.replace_one(self.conn,"EML-SYN-R",day=date(2026,11,26),author=author)
            self.assertFalse(lost_slot["created"])
            self.assertTrue(self.conn.execute("SELECT review_held_at FROM email_outbox").fetchone()[0])
            self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],1)
            REVIEW.reconcile_pending(self.conn,today=date(2026,11,27))
            out=REVIEW.replace_one(self.conn,"EML-SYN-R",day=date(2026,11,27),author=author)
            self.assertTrue(out["created"],out)
            old=self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-SYN-R'").fetchone()
            new=self.conn.execute("SELECT * FROM email_outbox WHERE id=?",(out["new_id"],)).fetchone()
            self.assertEqual(old["status"],"cancelled")
            self.assertEqual(new["status"],"awaiting_approval")
            self.assertEqual(new["to_addr"],old["to_addr"])
            self.assertEqual(new["send_at_beijing"],"2026-11-30 16:00")
            self.assertIsNone(new["approved_at"])
            self.assertIsNone(new["scheduled_at"])
            self.assertIsNone(new["sent_at"])
            self.assertIn(out["new_id"],REVIEW.reconcile_pending(self.conn,today=date(2026,11,27))["protected"])

    def test_incident_requeues_only_untouched_worker_release(self):
        import services as SV
        import lanjing_procurement_contact_research_service as PROC
        PROC.ensure_schema(self.conn)
        self.add_contact("CON-INFO","info@polymer.example")
        self.add_review_draft()
        REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        held=self.conn.execute("SELECT review_held_at FROM email_outbox").fetchone()[0]
        self.conn.execute("UPDATE email_outbox SET review_held_at=NULL")
        self.conn.execute("""UPDATE lanjing_generic_draft_reviews SET state='released',
                          reason='research_deadline_or_attempt_limit'""")
        SV.log_change(self.conn,"email_outbox","EML-SYN-R","review_held_at",held,None,
                      actor="lanjing_generic_review_worker",reason="synthetic deadline release")
        self.conn.execute("UPDATE change_log SET changed_at=? WHERE field='review_held_at' AND new_value IS NULL",
                          (REVIEW.INCIDENT_RELEASE_AT,))
        self.conn.execute("""INSERT INTO crm_procurement_research
            (customer_id,version,status,next_due_at,created_at,updated_at)
            VALUES('CUS-SYN-R','test','done_no_buyer','2026-12-25','2026-11-23','2026-11-25')""")
        # An approved or scheduled original is outside the repair boundary.
        self.conn.execute("UPDATE email_outbox SET status='scheduled',approval_status='approved'")
        self.assertEqual(REVIEW.reconcile_pending(self.conn,today=date(2026,11,30))["held"],[])
        self.conn.execute("UPDATE email_outbox SET status='awaiting_approval',approval_status='awaiting_approval'")
        result=REVIEW.reconcile_pending(self.conn,today=date(2026,11,30))
        self.assertEqual(result["held"],["EML-SYN-R"])
        self.assertEqual(result["replacement_ready"],[])
        self.assertEqual(self.conn.execute("SELECT status FROM crm_procurement_research").fetchone()[0],"retry")
        first=self.conn.execute("SELECT review_held_at FROM email_outbox").fetchone()[0]
        self.assertTrue(first)
        second=REVIEW.reconcile_pending(self.conn,today=date(2026,11,30))
        self.assertEqual(second["released"],[])
        self.assertEqual(self.conn.execute("SELECT review_held_at FROM email_outbox").fetchone()[0],first)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM change_log WHERE entity='crm_procurement_research' AND field='status'").fetchone()[0],1)

    def test_dependency_reopens_research_once_without_count_reset(self):
        import lanjing_procurement_contact_research_service as PROC
        PROC.ensure_schema(self.conn)
        self.add_contact("CON-INFO","info@polymer.example")
        self.add_review_draft()
        REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.conn.execute("""INSERT INTO crm_procurement_research
            (customer_id,version,status,attempt_count,next_due_at,created_at,updated_at)
            VALUES('CUS-SYN-R','test','done_no_buyer',1,'2026-12-25','2026-11-23','2026-11-25')""")
        with mock.patch.object(REVIEW,"_completed_ai_research_count",return_value=1):
            REVIEW.reconcile_pending(self.conn,today=date(2026,11,26))
            review=dict(self.conn.execute("SELECT * FROM lanjing_generic_draft_reviews").fetchone())
            REVIEW._record_prewrite_dependency(self.conn,review,"procurement_first:coverage_or_contact_review",date(2026,11,26))
            result=self.conn.execute("SELECT status,attempt_count FROM crm_procurement_research").fetchone()
            self.assertEqual(tuple(result),("retry",1))
            self.conn.execute("UPDATE crm_procurement_research SET status='done_no_buyer',next_due_at='2099-01-01'")
            REVIEW._record_prewrite_dependency(self.conn,review,"procurement_first:coverage_or_contact_review",date(2026,11,26))
            self.assertEqual(self.conn.execute("SELECT next_due_at FROM crm_procurement_research").fetchone()[0],"2099-01-01")
        self.assertEqual(self.conn.execute("SELECT generation_attempts FROM lanjing_generic_draft_reviews").fetchone()[0],0)
        self.assertTrue(self.conn.execute("SELECT review_held_at FROM email_outbox").fetchone()[0])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM change_log WHERE field='dependency_research_reopened'").fetchone()[0],1)

    def test_dependency_reopens_high_historical_cursor_once_without_reset(self):
        import lanjing_procurement_contact_research_service as PROC
        PROC.ensure_schema(self.conn)
        self.add_contact("CON-INFO","info@polymer.example")
        self.add_review_draft()
        REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.conn.execute("""INSERT INTO crm_procurement_research
            (customer_id,version,status,attempt_count,next_due_at,created_at,updated_at)
            VALUES('CUS-SYN-R','test','done_no_buyer',7,'2026-12-25','2026-11-23','2026-11-25')""")
        with mock.patch.object(REVIEW,"_completed_ai_research_count",return_value=1):
            REVIEW.reconcile_pending(self.conn,today=date(2026,11,26))
            review=dict(self.conn.execute("SELECT * FROM lanjing_generic_draft_reviews").fetchone())
            REVIEW._record_prewrite_dependency(self.conn,review,"procurement_first:coverage_or_contact_review",date(2026,11,26))
            self.assertEqual(tuple(self.conn.execute("SELECT status,attempt_count FROM crm_procurement_research").fetchone()),("deferred",7))
            self.conn.execute("UPDATE crm_procurement_research SET status='done_no_buyer',next_due_at='2099-01-01'")
            REVIEW._record_prewrite_dependency(self.conn,review,"procurement_first:coverage_or_contact_review",date(2026,11,26))
            self.assertEqual(self.conn.execute("SELECT next_due_at FROM crm_procurement_research").fetchone()[0],"2099-01-01")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM change_log WHERE field='dependency_research_reopened'").fetchone()[0],1)

    def test_completed_receipt_with_deferred_or_failed_outcome_stays_held(self):
        self.add_contact("CON-INFO","info@polymer.example")
        self.add_review_draft()
        REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        with mock.patch.object(REVIEW,"_completed_ai_research_count",return_value=1):
            for status in ("deferred","retry","result_review","identity_hold",""):
                with mock.patch.object(REVIEW,"_procurement_state",return_value=(1,status)):
                    out=REVIEW.reconcile_pending(self.conn,today=date(2026,11,30))
                self.assertEqual(out["released"],[])
                self.assertEqual(out["replacement_ready"],[])
                self.assertTrue(self.conn.execute("SELECT review_held_at FROM email_outbox").fetchone()[0])

    def test_owner_can_resume_generic_info_but_not_sales_worker_hold(self):
        import lanjing_held_review_policy as POLICY
        import services as AUDIT
        self.add_review_draft(recipient="enquiry@polymer.example")
        first = REVIEW.reconcile_pending(self.conn, today=date(2026,11,23))
        self.assertEqual(first["held"], ["EML-SYN-R"])
        hold = self.conn.execute(
            "SELECT review_held_at FROM email_outbox WHERE id='EML-SYN-R'"
        ).fetchone()[0]
        self.assertTrue(POLICY.manual_resume_allowed(self.conn,"EML-SYN-R"))
        self.conn.execute(
            "UPDATE email_outbox SET review_held_at=NULL WHERE id='EML-SYN-R'")
        POLICY.record_manual_resume(self.conn,"EML-SYN-R",hold,
                                    "2026-11-23 12:00:00")
        AUDIT.log_change(self.conn,"email_outbox","EML-SYN-R","review_held_at",
                         hold,None,reason="负责人恢复待审核",actor="usr_alex")
        again = REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.assertEqual(again["held"],[])
        self.assertEqual(self.conn.execute(
            "SELECT state FROM lanjing_generic_draft_reviews WHERE email_id='EML-SYN-R'"
        ).fetchone()[0],"released")
        self.assertIsNone(self.conn.execute(
            "SELECT approved_at FROM email_outbox WHERE id='EML-SYN-R'"
        ).fetchone()[0])

    def test_sales_worker_hold_cannot_be_manually_resumed(self):
        import lanjing_held_review_policy as POLICY
        self.add_review_draft(recipient="sales@polymer.example")
        REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.assertFalse(POLICY.manual_resume_allowed(self.conn,"EML-SYN-R"))

    def test_only_completed_new_provider_receipts_release_at_two(self):
        import lanjing_procurement_contact_research_service as PROCUREMENT
        PROCUREMENT.ensure_schema(self.conn)
        for column in ("receipt_source","receipt_id"):
            if column not in {
                    r["name"] for r in self.conn.execute(
                        "PRAGMA table_info(provider_call_audit)")}:
                self.conn.execute(
                    "ALTER TABLE provider_call_audit ADD COLUMN "+column+" TEXT")
        def model_receipt(n,*,source="new_codex_execution",status="completed"):
            self.conn.execute(
                """INSERT INTO provider_call_audit(
                   id,task_name,prompt_version,provider_mode,status,
                   skill_routing_version,customer_id,receipt_source,
                   receipt_id,started_at)
                   VALUES (?,'discover_procurement_contacts_v1',
                           'synthetic-fixture','codex',?,'fixture',
                           'CUS-SYN-R',?,?,?)""",
                ("PCA-SYN-"+str(n),status,source,"receipt-"+str(n),
                 "2026-11-24 09:%02d:00"%n))
        self.conn.execute(
            """INSERT INTO crm_procurement_research(
               customer_id,version,status,attempt_count,created_at,updated_at)
               VALUES('CUS-SYN-R','test','retry',5,'2026-11-20','2026-11-20')""")
        self.add_review_draft()
        REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.assertEqual(self.conn.execute(
            "SELECT base_research_attempts FROM lanjing_generic_draft_reviews"
        ).fetchone()[0],5)
        self.conn.execute(
            "UPDATE crm_procurement_research SET attempt_count=6,status='retry'")
        mid=REVIEW.reconcile_pending(self.conn,today=date(2026,11,24))
        self.assertEqual(mid["released"],[])
        self.assertEqual(self.conn.execute(
            "SELECT research_attempts FROM lanjing_generic_draft_reviews"
        ).fetchone()[0],0)  # No AI: worker pass is NOT research completion
        model_receipt(1,source="cached")
        model_receipt(2,status="failed")
        REVIEW.reconcile_pending(self.conn,today=date(2026,11,24))
        self.assertEqual(self.conn.execute(
            "SELECT research_attempts FROM lanjing_generic_draft_reviews"
        ).fetchone()[0],0)
        model_receipt(3)
        REVIEW.reconcile_pending(self.conn,today=date(2026,11,24))
        self.assertEqual(self.conn.execute(
            "SELECT research_attempts FROM lanjing_generic_draft_reviews"
        ).fetchone()[0],1)
        self.conn.execute(
            "UPDATE crm_procurement_research SET attempt_count=7,status='done_no_buyer'")
        model_receipt(4,source="new_http_execution")
        after=REVIEW.reconcile_pending(self.conn,today=date(2026,11,24))
        self.assertEqual(after["released"],[])
        self.assertEqual(after["held"],["EML-SYN-R"])
        self.assertEqual(self.conn.execute(
            "SELECT research_attempts FROM lanjing_generic_draft_reviews"
        ).fetchone()[0],2)

    def test_inactive_cancelled_email_review_is_closed_without_touching_email(self):
        self.add_review_draft()
        first=REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.assertEqual(first["held"],["EML-SYN-R"])
        previous=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-SYN-R'").fetchone())
        self.conn.execute(
            """UPDATE email_outbox SET status='cancelled',
               approval_status='revoked' WHERE id='EML-SYN-R'""")
        outcome=REVIEW.reconcile_pending(self.conn,today=date(2026,11,24))
        self.assertEqual(outcome["closed_terminal_originals"],[{
            "email_id":"EML-SYN-R","old_state":"research",
            "state":"closed_original_cancelled"}])
        self.assertEqual(self.conn.execute(
            "SELECT state FROM lanjing_generic_draft_reviews "
            "WHERE email_id='EML-SYN-R'").fetchone()[0],
            "closed_original_cancelled")
        after=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-SYN-R'").fetchone())
        self.assertEqual(after["status"],"cancelled")
        self.assertEqual(after["approval_status"],"revoked")
        self.assertEqual(after["subject"],previous["subject"])
        self.assertEqual(after["body_text"],previous["body_text"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM change_log WHERE "
            "entity='lanjing_generic_draft_reviews' "
            "AND entity_id='EML-SYN-R' AND field='state'"
        ).fetchone()[0],1)
        self.assertEqual(REVIEW.reconcile_pending(
            self.conn,today=date(2026,11,24))["closed_terminal_originals"],[])

    def test_sent_email_review_is_closed_without_creating_followup(self):
        self.add_review_draft()
        REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.conn.execute(
            """UPDATE email_outbox SET status='sent',approval_status='approved',
               sent_at='2026-11-23 17:35:00'
               WHERE id='EML-SYN-R'""")
        result=REVIEW.reconcile_pending(self.conn,today=date(2026,11,24))
        self.assertEqual(result["closed_terminal_originals"][0]["state"],
                         "closed_original_sent")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)
        self.assertEqual(self.conn.execute(
            "SELECT sent_at FROM email_outbox WHERE id='EML-SYN-R'").fetchone()[0],
            "2026-11-23 17:35:00")

    def test_legacy_released_false_ai_count_is_audit_corrected_without_reholding(self):
        import services as SV
        self.add_review_draft()
        REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        old_hold=self.conn.execute(
            "SELECT review_held_at FROM email_outbox WHERE id='EML-SYN-R'"
        ).fetchone()[0]
        self.conn.execute(
            """UPDATE email_outbox SET review_held_at=NULL
               WHERE id='EML-SYN-R'""")
        self.conn.execute(
            """UPDATE lanjing_generic_draft_reviews SET
               state='released',research_attempts=2,
               reason='research_deadline_or_attempt_limit'
               WHERE email_id='EML-SYN-R'""")
        SV.log_change(
            self.conn,"email_outbox","EML-SYN-R","review_held_at",
            old_hold,None,actor="lanjing_generic_review_worker",
            reason="Synthetic legacy incorrect completion")
        updated=REVIEW.reconcile_pending(self.conn,today=date(2026,11,24))
        self.assertEqual(updated["corrected_legacy_ai_counts"],[{
            "email_id":"EML-SYN-R","old_count":2,"verified_ai_count":0}])
        row=self.conn.execute(
            """SELECT state,research_attempts,reason
               FROM lanjing_generic_draft_reviews
               WHERE email_id='EML-SYN-R'""").fetchone()
        self.assertEqual(row["state"],"released")
        self.assertEqual(row["research_attempts"],0)
        self.assertEqual(row["reason"],
                         "released_legacy_non_ai_attempts_corrected")
        self.assertIsNone(self.conn.execute(
            "SELECT review_held_at FROM email_outbox WHERE id='EML-SYN-R'"
        ).fetchone()[0])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM change_log WHERE entity='lanjing_generic_draft_reviews' "
            "AND entity_id='EML-SYN-R' AND field='research_attempts'"
        ).fetchone()[0],1)
        self.assertEqual(REVIEW.reconcile_pending(
            self.conn,today=date(2026,11,24))[
                "corrected_legacy_ai_counts"],[])

    def test_first_party_person_mailbox_mx_to_real_new_pending_email_chain(self):
        """Actual verification + priority + outbox transaction; synthetic data."""
        import lanjing_procurement_contact_research_service as RESEARCH
        self.conn.execute(
            """UPDATE customers SET domain='highgrade.in'
               WHERE id='CUS-SYN-R'""")
        self.add_review_draft(recipient="info@highgrade.in")
        first=REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.assertEqual(first["held"],["EML-SYN-R"])
        self.conn.execute(
            """INSERT INTO contacts(
               id,customer_id,name,role,role_class,email,source,notes,
               verify_result,is_do_not_send)
               VALUES('CON-SYN-RD','CUS-SYN-R','Lina Perez',
               'R&D Manager','技术研发','lina@highgrade.in',?,
               '证据等级：已读取源页面','待核验',0)""",
            (RESEARCH.SOURCE_PREFIX+"https://highgrade.in/team",))
        verified=RESEARCH.verify_pending_named_for_generic_review(
            self.conn,limit=2,
            fetch_fn=lambda url,company:(
                "Synthetic Review Polymer. "
                "Lina Perez R&D Manager lina@highgrade.in"),
            check_fn=lambda email,check_mx=True:
                {"result":"通过","mx_status":"ok"})
        self.assertEqual(verified["verified"],1)
        self.assertTrue(REVIEW._confirmed_current_named(dict(self.conn.execute(
            "SELECT * FROM contacts WHERE id='CON-SYN-RD'").fetchone())))
        selected=REVIEW.reconcile_pending(self.conn,today=date(2026,11,24))
        self.assertEqual(selected["replacement_ready"][0]["contact_id"],
                         "CON-SYN-RD")
        sender={"user_id":"usr_alex","mailbox_account_id":"mail-syn",
                "signature_hash":"synthetic-signature",
                "sender_email":"alex@lanjingchemical.com",
                "sender_display_name":"Alex Li"}
        with (mock.patch("multi_sales_email_policy.ai_sender_context",
                         return_value=sender),
              mock.patch("multi_sales_email_policy.native_employee_drafts_enabled",
                         return_value=False),
              mock.patch("customer_lifecycle_service.automatic_outreach_guard",
                         return_value={"allowed":True,"blocked":None}),
              mock.patch("email_ai_provider.provider_status",
                         return_value={"mode":"codex","effective_model":"synthetic"})):
            result=REVIEW.replace_one(
                self.conn,"EML-SYN-R",day=date(2026,11,24),
                author=lambda _conn,_customer,_contact:(
                    "Polymer additive supply | Lanjing",
                    "Hello Lina,\n\nWe can supply polymer stabilizers, and "
                    "share technical documentation for review. Would that "
                    "be relevant to your team?\n\nBest regards,\nAlex Li",
                    "ai_provider"))
        self.assertTrue(result["created"],result)
        old=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-SYN-R'").fetchone())
        new=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",
            (result["new_id"],)).fetchone())
        self.assertEqual(old["status"],"cancelled")
        self.assertEqual(new["status"],"awaiting_approval")
        self.assertEqual(new["approval_status"],"awaiting_approval")
        self.assertEqual(new["contact_id"],"CON-SYN-RD")
        self.assertEqual(new["to_addr"],"lina@highgrade.in")
        self.assertEqual(old["task_id"],new["task_id"])
        self.assertIsNone(new["approved_at"])
        self.assertIsNone(new["sent_at"])
        self.assertIsNone(new["smtp_message_id"])

    def test_budget_deferral_does_not_consume_research_attempts(self):
        import lanjing_procurement_contact_research_service as PROCUREMENT
        PROCUREMENT.ensure_schema(self.conn)
        self.conn.execute(
            """INSERT INTO crm_procurement_research(
               customer_id,version,status,attempt_count,created_at,updated_at)
               VALUES('CUS-SYN-R','test','retry',5,'2026-11-20','2026-11-20')""")
        self.add_review_draft()
        REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.conn.execute(
            "UPDATE crm_procurement_research SET attempt_count=7,status='deferred'")
        for _ in range(3):
            r=REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
            self.assertEqual(r["released"],[])
        entry=self.conn.execute(
            "SELECT research_attempts,base_research_attempts,state "
            "FROM lanjing_generic_draft_reviews").fetchone()
        self.assertEqual((entry["research_attempts"],entry["base_research_attempts"],
                          entry["state"]),(0,7,"research"))

    def test_20261123_budget_false_release_is_requeued_once(self):
        import lanjing_procurement_contact_research_service as PROCUREMENT
        import services as SV
        PROCUREMENT.ensure_schema(self.conn)
        self.conn.execute(
            """INSERT INTO crm_procurement_research(
               customer_id,version,status,attempt_count,created_at,updated_at)
               VALUES('CUS-SYN-R','test','retry',5,'2026-11-20','2026-11-20')""")
        self.add_review_draft()
        REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.conn.execute(
            "UPDATE crm_procurement_research SET attempt_count=7,status='deferred'")
        before=self.conn.execute(
            "SELECT review_held_at FROM email_outbox WHERE id='EML-SYN-R'"
        ).fetchone()[0]
        self.conn.execute(
            """UPDATE lanjing_generic_draft_reviews SET
               state='released',reason='human_manual_resume',
               research_attempts=2,base_research_attempts=5""")
        self.conn.execute(
            "UPDATE email_outbox SET review_held_at=NULL WHERE id='EML-SYN-R'")
        SV.log_change(self.conn,"email_outbox","EML-SYN-R",
                      "review_held_at",before,None,
                      actor="lanjing_generic_review_worker",
                      reason="Synthetic earlier budget-deferred automatic release")
        revived=REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.assertEqual(revived["held"],["EML-SYN-R"])
        record=self.conn.execute(
            "SELECT state,research_attempts,base_research_attempts "
            "FROM lanjing_generic_draft_reviews").fetchone()
        self.assertEqual(tuple(record),("research",0,7))
        self.assertEqual(REVIEW.reconcile_pending(
            self.conn,today=date(2026,11,23))["released"],[])

    def test_thread_remains_visible_and_never_held(self):
        self.add_review_draft(threaded=True)
        result=REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.assertEqual(result["protected"],["EML-SYN-R"])
        self.assertIsNone(self.conn.execute(
            "SELECT review_held_at FROM email_outbox WHERE id='EML-SYN-R'"
        ).fetchone()[0])

    def test_failed_atomic_replacement_rolls_back_original(self):
        self.add_contact("CON-SYN-INFO","info@polymer.example")
        self.add_review_draft(recipient="sales@polymer.example")
        initial=REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.assertEqual(initial["replacement_ready"][0]["contact_id"],
                         "CON-SYN-INFO")
        sender={"user_id":"usr_syn","mailbox_account_id":"mail_syn",
                "signature_hash":"syn_hash"}
        with (mock.patch("multi_sales_email_policy.ai_sender_context",
                         return_value=sender),
              mock.patch("lanjing_initial_outreach_service.copy_errors",
                         return_value=[]),
              mock.patch("email_ai_provider.provider_status",
                         return_value={"mode":"codex","effective_model":"test"}),
              mock.patch("agent_work_service._create_email_draft",
                         side_effect=RuntimeError("synthetic insertion failure"))):
            result=REVIEW.replace_one(
                self.conn,"EML-SYN-R",day=date(2026,11,23),
                author=lambda conn,customer,contact:
                    ("Synthetic additive supply",
                     "Hello, we can supply polymer additives.","ai_provider"))
        self.assertFalse(result["created"])
        self.assertTrue(result["original_unchanged"])
        original=self.conn.execute(
            "SELECT status,approval_status,review_held_at FROM email_outbox "
            "WHERE id='EML-SYN-R'").fetchone()
        self.assertEqual(original["status"],"awaiting_approval")
        self.assertEqual(original["approval_status"],"awaiting_approval")
        self.assertTrue(original["review_held_at"])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_outbox").fetchone()[0],1)

    def test_successful_replacement_reuses_task_and_requires_new_approval(self):
        self.add_contact("CON-SYN-INFO","info@polymer.example")
        self.add_review_draft(recipient="sales@polymer.example")
        REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        sender={"user_id":"usr_syn","mailbox_account_id":"mail_syn",
                "signature_hash":"syn_hash"}
        def insert_synthetic_new(conn,customer,contact,task_id,candidate_id,
                                 state,proposal,*,actor):
            draft={"to_addr":contact["email"],"cc":"",
                   "subject":proposal["subject"],
                   "body_text":"Hello synthetic buyer",
                   "body_html":"<p>Hello synthetic buyer</p>",
                   "attachments_json":"[]","send_at_beijing":None}
            digest=EOS.compute_content_hash(draft)
            conn.execute(
                """INSERT INTO email_outbox(
                   id,customer_id,contact_id,task_id,to_addr,cc,subject,
                   body_text,body_html,attachments_json,content_hash,status,
                   approval_status,created_at,updated_at,references_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,'awaiting_approval',
                          'awaiting_approval','2026-11-23','2026-11-23','[]')""",
                ("EML-SYN-NEW",customer["id"],contact["id"],task_id,
                 draft["to_addr"],draft["cc"],draft["subject"],
                 draft["body_text"],draft["body_html"],
                 draft["attachments_json"],digest))
            return {"created":True,"outbox_id":"EML-SYN-NEW"}
        with (mock.patch("multi_sales_email_policy.ai_sender_context",
                         return_value=sender),
              mock.patch("lanjing_initial_outreach_service.copy_errors",
                         return_value=[]),
              mock.patch("lanjing_initial_outreach_service.approval_errors",
                         return_value=[]),
              mock.patch("email_outbox_service.outbound_closing_errors",
                         return_value=[]),
              mock.patch("email_outbox_service.mandatory_ai_source_errors",
                         return_value=[]),
              mock.patch("email_ai_provider.provider_status",
                         return_value={"mode":"codex","effective_model":"test"}),
              mock.patch("agent_work_service._create_email_draft",
                         side_effect=insert_synthetic_new)):
            result=REVIEW.replace_one(
                self.conn,"EML-SYN-R",day=date(2026,11,23),
                author=lambda conn,customer,contact:
                    ("Synthetic additive supply","Hello, we can supply polymer additives.",
                     "ai_provider"))
        self.assertTrue(result["created"],result)
        rows=[dict(r) for r in self.conn.execute(
            "SELECT id,task_id,to_addr,status,approval_status,approved_at "
            "FROM email_outbox ORDER BY id")]
        self.assertEqual(len(rows),2)
        old=next(x for x in rows if x["id"]=="EML-SYN-R")
        new=next(x for x in rows if x["id"]=="EML-SYN-NEW")
        self.assertEqual(old["status"],"cancelled")
        self.assertEqual(new["status"],"awaiting_approval")
        self.assertEqual(new["approval_status"],"awaiting_approval")
        self.assertIsNone(new["approved_at"])
        self.assertEqual(old["task_id"],new["task_id"])
        self.assertEqual(new["to_addr"],"info@polymer.example")
        self.assertEqual(self.conn.execute(
            "SELECT replacement_email_id FROM lanjing_generic_draft_reviews"
        ).fetchone()[0],"EML-SYN-NEW")
        self.assertFalse(REVIEW.replace_one(
            self.conn,"EML-SYN-R",day=date(2026,11,23))["created"])

    def test_actual_outbox_engine_atomic_named_replacement_without_smtp(self):
        """Use the real AWS insert/renderer, not a mocked successful insert.

        Only the external AI text/employee ownership are synthetic inputs.
        This exercises recipient decision, audit, original cancellation,
        draft persistence, and original task/thread preservation.
        """
        self.add_review_draft(recipient="sales@polymer.example")
        REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.add_contact("CON-SYN-DIRECT","alice@polymer.example",
                         "Alice Brown","Procurement Manager")
        self.conn.execute(
            """UPDATE contacts SET role_class='采购',
               source='External Agent API:public_procurement_research:https://polymer.example/team',
               verify_note='current_first_party_named_role_and_mx_verified',
               notes='Synthetic original page has literal name, role and email'
               WHERE id='CON-SYN-DIRECT'""")
        self.conn.commit()
        state=REVIEW.reconcile_pending(self.conn,today=date(2026,11,23))
        self.assertEqual(state["replacement_ready"][0]["contact_id"],
                         "CON-SYN-DIRECT")
        sender={"user_id":"usr_alex","mailbox_account_id":"mail-syn",
                "signature_hash":"synthetic-signature",
                "sender_email":"alex@lanjingchemical.com",
                "sender_display_name":"Alex Li"}
        with (mock.patch("multi_sales_email_policy.ai_sender_context",
                         return_value=sender),
              mock.patch("multi_sales_email_policy.native_employee_drafts_enabled",
                         return_value=False),
              mock.patch("customer_lifecycle_service.automatic_outreach_guard",
                         return_value={"allowed":True,"blocked":None}),
              mock.patch("email_ai_provider.provider_status",
                         return_value={"mode":"codex","effective_model":"gpt-6.1-sol"})):
            outcome=REVIEW.replace_one(
                self.conn,"EML-SYN-R",day=date(2026,11,23),
                author=lambda _conn,_customer,_contact:(
                    "Antioxidant supply | Qingdao Lanjing Chemical",
                    "Hello Alice,\n\nWe can supply polymer antioxidants "
                    "from China and provide technical documentation for "
                    "your review. Are these additives relevant to your "
                    "masterbatch production?\n\nBest regards,\nAlex Li",
                    "ai_provider"))
        self.assertTrue(outcome["created"],outcome)
        old=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-SYN-R'").fetchone())
        fresh=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",
            (outcome["new_id"],)).fetchone())
        self.assertEqual(old["status"],"cancelled")
        self.assertEqual(old["approval_status"],"revoked")
        self.assertEqual(old["to_addr"],"sales@polymer.example")
        self.assertEqual(fresh["to_addr"],"alice@polymer.example")
        self.assertEqual(fresh["contact_id"],"CON-SYN-DIRECT")
        self.assertEqual(fresh["status"],"awaiting_approval")
        self.assertEqual(fresh["approval_status"],"awaiting_approval")
        self.assertEqual(fresh["task_id"],old["task_id"])
        self.assertIsNone(fresh["approved_at"])
        self.assertIsNone(fresh["scheduled_at"])
        self.assertIsNone(fresh["sent_at"])
        self.assertIsNone(fresh["in_reply_to"])
        self.assertIsNone(fresh["smtp_message_id"])
        self.assertEqual(self.conn.execute(
            "SELECT replacement_email_id FROM lanjing_generic_draft_reviews "
            "WHERE email_id='EML-SYN-R'").fetchone()[0],outcome["new_id"])

    def test_provider_copy_for_new_recipient_does_not_require_luoke_link(self):
        """No old Luoke customer link is normal for genuinely new prospects.

        This test executes the real CRM authoring context builder and all
        internal protections. Only external history resolution and model
        generation are injected synthetic dependencies.
        """
        import lanjing_verified_research_outreach_service as COPY
        import provider_product_identity as IDENTITY
        import tempfile
        from pathlib import Path
        # The production technical registry is deliberately not copied into
        # isolated worktrees. This test checks history context, not grades.
        fixture=tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        registry=Path(fixture.name)/"provider_product_identity.json"
        registry.write_text('{"records":[]}',encoding="utf-8")
        identity_path=mock.patch.object(IDENTITY,"PATH",registry)
        identity_path.start()
        IDENTITY._load.cache_clear()
        self.addCleanup(identity_path.stop)
        self.addCleanup(IDENTITY._load.cache_clear)
        self.add_review_draft(recipient="sales@polymer.example")
        self.conn.execute(
            """INSERT INTO email_outbox(
               id,customer_id,to_addr,subject,status,approval_status,
               sent_at,created_at,updated_at)
               VALUES('EML-SENT-PREV','CUS-SYN-R','info@polymer.example',
               'Prior company introduction','sent','approved',
               '2026-11-20 09:00:00','2026-11-20','2026-11-20')""")
        self.add_contact("CON-SYN-DIRECT","alice@polymer.example",
                         "Alice Brown","Procurement Manager")
        customer=dict(self.conn.execute(
            "SELECT * FROM customers WHERE id='CUS-SYN-R'").fetchone())
        contact=dict(self.conn.execute(
            "SELECT * FROM contacts WHERE id='CON-SYN-DIRECT'").fetchone())
        empty_history={"restrictions":[],"historical_only":{},
                       "evidence":[],"contacts":[]}
        sender={"user_id":"usr_alex","mailbox_account_id":"mail-syn",
                "signature_hash":"synthetic-signature",
                "sender_email":"alex@lanjingchemical.com",
                "sender_display_name":"Alex Li"}
        with (mock.patch("lanjing_initial_outreach_service._facts",
                         return_value=(customer,empty_history)) as facts,
              mock.patch("multi_sales_email_policy.ai_sender_context",
                         return_value=sender),
              mock.patch("email_ai_provider.provider_status",
                         return_value={"callable":True,"mode":"codex",
                                       "effective_model":"gpt-6.1-sol"}),
              mock.patch("email_ai_provider.generate_initial_outreach",
                         return_value={
                             "suggested_subject":"Antioxidant supply | Lanjing",
                             "suggested_body":(
                                 "Hello Alice,\n\nWe supply polymer "
                                 "additives from China. Are you evaluating "
                                 "new sources?\n\nBest regards,\nAlex Li")}) as ai):
            diagnostics={}
            subject,body,origin=COPY._ai_first_touch_copy(
                self.conn,customer,contact,
                parallel_recipient=True,rejection_info=diagnostics)
        self.assertEqual(origin,"ai_provider")
        self.assertIn("Antioxidant",subject)
        self.assertIn("Alice",body)
        self.assertEqual(ai.call_count,1)
        ai_context=ai.call_args.args[0]
        self.assertEqual(
            ai_context["business_relation_state"],
            "new_named_recipient_existing_company_outbound")
        self.assertEqual(
            ai_context["prior_company_outbound_to_other_recipients"][0]["recipient"],
            "info@polymer.example")
        self.assertFalse(
            ai_context["prior_company_outbound_to_other_recipients"][0][
                "new_named_recipient_previously_received_this"])
        self.assertEqual(len(facts.call_args_list),1)
        self.assertEqual(facts.call_args.kwargs["require_link"],False)
        self.assertEqual(facts.call_args.args[2],"alice@polymer.example")


if __name__ == "__main__":
    unittest.main()
