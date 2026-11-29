"""Human category approval -> one approval-only draft, never an outbound send."""
import os
import sqlite3
import tempfile
from unittest.mock import patch

import category_first_touch_service as FIRST
import prospect_category_promotion_service as CATEGORY
import prospect_promotion_service as PROMOTE
REAL_AI_MESSAGE=FIRST._ai_message
AI_TEST_COPY={
    "subject":"Polymer additives introduction | Lanjing Chemical",
    "body":("Dear Atlas Masterbatch Team,\\n\\nI am Alex Li from Qingdao "
            "Lanjing Chemical. We supply polymer additives from China. "
            "We noticed your public UV/light stabilizer category. "
            "Would your purchasing team be interested in reviewing "
            "a short catalogue of polymer additives from China? "
            "Please let me know the right technical or procurement colleague."),
    "provider":{"mode":"codex","model":"synthetic-test"},
    "provider_calls":1,
    "metadata":{"copy_origin":"ai_provider","test_fixture":True},
}
from test_prospect_category_production import ProductionCategoryTests,NOTE


class CategoryFirstTouchTests(ProductionCategoryTests):
    def setUp(self):
        super().setUp()
        brand=patch.object(FIRST.BRAND,"PUBLIC_BRAND","lanjing")
        brand.start()
        self.addCleanup(brand.stop)
        ai=patch.object(FIRST,"_ai_message",return_value=AI_TEST_COPY)
        ai.start()
        self.addCleanup(ai.stop)

    def _promote(self):
        pre=PROMOTE.category_promotion_preflight(self.conn,"PRO-PROD")
        self.assertTrue(pre["eligible"],pre["reasons"])
        result=PROMOTE.promote_candidate(
            self.conn,"PRO-PROD",actor="human_category_review",
            category_review_hash=pre["review_hash"],
            category_confirmation=CATEGORY.REQUIRED_CONFIRMATION,
            category_note=NOTE,
        )
        self.conn.commit()
        return result

    def test_v3_fix_sender_snapshot_passes_into_ai_and_draft(self):
        import email_ai_provider as AIP
        import multi_sales_email_policy as SENDER
        self._promote()
        customer=dict(self.conn.execute("SELECT * FROM customers WHERE source_ref='PRO-PROD'").fetchone())
        contact=dict(self.conn.execute("SELECT * FROM contacts WHERE customer_id=?",(customer["id"],)).fetchone())
        sender={"user_id":"usr_alex","mailbox_account_id":"MAIL-SYN","signature_hash":"synthetic-hash",
                "sender_display_name":"Synthetic Sender","sender_email":"sender@synthetic.example"}
        proposed={"suggested_subject":"Polymer additive supply","suggested_body":"Dear team, we supply polymer additives. May I ask whether you source these products?","confidence":.9}
        with patch.object(SENDER,"ai_sender_context",return_value=sender),patch.object(AIP,"provider_status",return_value={"callable":True,"mode":"codex","effective_model":"mock"}),patch.object(AIP,"generate_initial_outreach",return_value=proposed) as model,patch("lanjing_initial_outreach_service.copy_errors",return_value=[]):
            result=REAL_AI_MESSAGE(self.conn,customer,contact,["Masterbatch Production"])
        self.assertEqual(result["sender_binding"]["signature_hash"],"synthetic-hash")
        self.assertEqual(model.call_args.args[0]["company_identity"]["sender_name"],"Synthetic Sender")
        self.assertEqual(result["recipient_binding"]["contact_id"],contact["id"])
        payload=model.call_args.args[0]
        import ai_product_master_service as MASTER
        self.assertEqual(payload["seller_catalogue"],MASTER.load(self.conn))
        self.assertEqual(payload["allowed_products"],payload["seller_catalogue"])
        self.assertEqual(payload["product_matches"],[])
        self.assertEqual(payload["contact"]["email"],contact["email"])
        self.assertIn("worth forwarding",payload["strategy"]["objective"])
        self.assertNotIn("No SKU,", " ".join(payload["constraints"]))
        self.assertIn("Do not imply this customer buys", " ".join(payload["constraints"]))

    def test_no_draft_before_explicit_human_promotion(self):
        before=self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0]
        out=FIRST.prepare(self.conn,"PRO-PROD",ai_draft=AI_TEST_COPY)
        self.assertEqual(out["blocked"],"human_category_promotion_not_completed")
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],before)

    def test_human_promotion_creates_one_approval_only_draft(self):
        promoted=self._promote()
        before={t:self.conn.execute("SELECT COUNT(*) FROM "+t).fetchone()[0]
                for t in ("tasks","email_outbox","whatsapp_outbox")}
        with patch("agent_work_service.EC.check",return_value={
                "result":"通过","mx_status":"ok","note":"mock verified"}):
            out=FIRST.prepare(self.conn,"PRO-PROD",ai_draft=AI_TEST_COPY)
        self.assertTrue(out["ok"],out)
        self.conn.commit()
        self.assertEqual(out["customer_id"],promoted["customer_id"])
        self.assertEqual(out["status"],"awaiting_approval")
        self.assertEqual(out["provider_calls"],1)
        self.assertTrue(out["no_send"])
        self.assertEqual(
            {t:self.conn.execute("SELECT COUNT(*) FROM "+t).fetchone()[0]-v
             for t,v in before.items()},
            {"tasks":1,"email_outbox":1,"whatsapp_outbox":0},
        )
        row=self.conn.execute("SELECT * FROM email_outbox WHERE id=?",
                              (out["outbox_id"],)).fetchone()
        self.assertEqual(row["approval_status"],"awaiting_approval")
        self.assertEqual(row["status"],"awaiting_approval")
        self.assertEqual(row["to_addr"],"info@atlasmasterbatch.example")
        self.assertIn("Qingdao Lanjing Chemical",row["body_text"])
        self.assertNotIn("trading and export company",row["body_text"])
        self.assertNotIn("you purchase",row["body_text"])
        self.assertNotIn("AO-168",row["body_text"])
        self.assertNotIn("FOB",row["body_text"])
        self.assertIn("UV/light stabilizer",row["body_text"])
        repeat=FIRST.prepare(self.conn,"PRO-PROD",ai_draft=AI_TEST_COPY)
        self.assertEqual(repeat["blocked"],"already_has_email_outbox")
        self.conn.rollback()

    def test_mx_failure_does_not_leave_partial_task_or_outbox(self):
        self._promote()
        before_tasks=self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        with patch("agent_work_service.EC.check",return_value={
                "result":"无MX","mx_status":"none","note":"invalid for test"}):
            result=FIRST.prepare(self.conn,"PRO-PROD",ai_draft=AI_TEST_COPY)
        self.assertEqual(result["blocked"],"contact_email_not_sendable")
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],before_tasks)

    def _add_business_contact(self):
        now="2026-10-26 12:00:00"
        self.conn.execute(
            """INSERT INTO prospect_contacts(
               id,candidate_id,email,source_url,source_type,
               verification_status,role_type,is_gateway,confidence,
               created_at,updated_at)
               VALUES('PEC-BUYER','PRO-PROD','purchasing@atlasmasterbatch.example',
               'https://atlasmasterbatch.example/contact','company_contact_page',
               'accepted','procurement',0,0.78,?,?)""",(now,now),
        )
        self.conn.commit()

    def test_first_touch_prefers_verified_procurement_over_primary_gateway(self):
        self._add_business_contact()
        self._promote()
        seen=[]
        def check(email,check_mx=True):
            seen.append(email)
            return {"result":"通过","mx_status":"ok","note":"mock successful"}
        with patch("agent_work_service.EC.check",side_effect=check):
            result=FIRST.prepare(self.conn,"PRO-PROD",ai_draft=AI_TEST_COPY)
        self.assertTrue(result["ok"],result)
        self.conn.commit()
        self.assertEqual(seen,["purchasing@atlasmasterbatch.example"])
        mail=self.conn.execute("SELECT to_addr,status FROM email_outbox").fetchone()
        self.assertEqual(mail["to_addr"],"purchasing@atlasmasterbatch.example")
        self.assertEqual(mail["status"],"awaiting_approval")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],1)

    def test_failed_first_procurement_mx_falls_back_to_official_gateway(self):
        self._add_business_contact()
        self._promote()
        seen=[]
        def check(email,check_mx=True):
            seen.append(email)
            return ({"result":"无MX","mx_status":"none","note":"mock invalid"}
                    if email.startswith("purchasing@") else
                    {"result":"通过","mx_status":"ok","note":"mock valid"})
        with patch("agent_work_service.EC.check",side_effect=check):
            result=FIRST.prepare(self.conn,"PRO-PROD",ai_draft=AI_TEST_COPY)
        self.assertTrue(result["ok"],result)
        self.conn.commit()
        self.assertEqual(seen,["purchasing@atlasmasterbatch.example",
                               "info@atlasmasterbatch.example"])
        self.assertEqual(
            self.conn.execute("SELECT to_addr FROM email_outbox").fetchone()[0],
            "info@atlasmasterbatch.example",
        )
        self.assertEqual(FIRST.prepare(self.conn,"PRO-PROD",ai_draft=AI_TEST_COPY)["blocked"],
                         "already_has_email_outbox")
        self.conn.rollback()

    def test_all_linked_emails_fail_without_creating_first_touch(self):
        self._add_business_contact()
        self._promote()
        before_tasks=self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        seen=[]
        def check(email,check_mx=True):
            seen.append(email)
            return {"result":"无MX","mx_status":"none","note":"mock invalid"}
        with patch("agent_work_service.EC.check",side_effect=check):
            result=FIRST.prepare(self.conn,"PRO-PROD",ai_draft=AI_TEST_COPY)
        self.assertEqual(result["blocked"],"contact_email_not_sendable")
        self.assertEqual(result["checked_contacts"],2)
        self.assertEqual(len(seen),2)
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],before_tasks)

    def test_approval_capacity_checked_before_any_mx_validation(self):
        self._promote()
        with (patch.object(FIRST.BUDGET,"check",return_value={"allowed":False}),
              patch("agent_work_service.EC.check",
                    side_effect=AssertionError("must not verify when full"))):
            result=FIRST.prepare(self.conn,"PRO-PROD",ai_draft=AI_TEST_COPY)
        self.assertEqual(result["blocked"],"pending_approval_capacity_full")
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_do_not_send_contact_skipped_even_when_procurement(self):
        self._add_business_contact()
        promoted=self._promote()
        self.conn.execute(
            """UPDATE contacts SET is_do_not_send=1
               WHERE customer_id=? AND LOWER(email)=?""",
            (promoted["customer_id"],"purchasing@atlasmasterbatch.example"),
        )
        self.conn.commit()
        verified=[]
        def check(email,check_mx=True):
            verified.append(email)
            return {"result":"通过","mx_status":"ok","note":"mock"}
        with patch("agent_work_service.EC.check",side_effect=check):
            result=FIRST.prepare(self.conn,"PRO-PROD",ai_draft=AI_TEST_COPY)
        self.assertTrue(result["ok"],result)
        self.conn.commit()
        self.assertEqual(verified,["info@atlasmasterbatch.example"])
        self.assertEqual(
            self.conn.execute("SELECT to_addr FROM email_outbox").fetchone()[0],
            "info@atlasmasterbatch.example",
        )

    def test_email_validation_remains_bounded_to_three_linked_contacts(self):
        stamp="2026-10-26 12:00:00"
        for n in range(4):
            self.conn.execute(
                """INSERT INTO prospect_contacts(
                   id,candidate_id,email,source_url,source_type,
                   verification_status,role_type,is_gateway,confidence,
                   created_at,updated_at)
                   VALUES(?, 'PRO-PROD', ?,
                   'https://atlasmasterbatch.example/contact','company_contact_page',
                   'accepted','technical',0,0.8,?,?)""",
                (f"PEC-TECH-{n}",f"tech{n}@atlasmasterbatch.example",stamp,stamp),
            )
        self.conn.commit()
        self._promote()
        checked=[]
        def check(email,check_mx=True):
            checked.append(email)
            return {"result":"无MX","mx_status":"none","note":"mock"}
        with patch("agent_work_service.EC.check",side_effect=check):
            result=FIRST.prepare(self.conn,"PRO-PROD",ai_draft=AI_TEST_COPY)
        self.assertEqual(result["blocked"],"contact_email_not_sendable")
        self.assertEqual(result["checked_contacts"],3)
        self.assertEqual(len(checked),3)
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_old_or_unrelated_customer_activity_blocks_repeated_cold_draft(self):
        promoted=self._promote()
        self.conn.execute(
            """INSERT INTO email_outbox(
                  id,customer_id,to_addr,subject,body_text,status,approval_status,
                  created_at,updated_at)
               VALUES('EML-OLD',?,'info@atlasmasterbatch.example','Prior message','Hello',
                      'cancelled','cancelled','2026-10-26','2026-10-26')""",
            (promoted["customer_id"],),
        )
        self.assertEqual(FIRST.prepare(self.conn,"PRO-PROD",ai_draft=AI_TEST_COPY)["blocked"],
                         "already_has_email_outbox")
        self.conn.rollback()

    def test_scope_requires_lanjing_identity(self):
        self._promote()
        with patch.object(FIRST.BRAND,"PUBLIC_BRAND","luoke"):
            self.assertEqual(FIRST.prepare(self.conn,"PRO-PROD",ai_draft=AI_TEST_COPY)["blocked"],
                             "lanjing_brand_required")
        self.conn.rollback()

    def _on_disk(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        filename=os.path.join(folder.name,"test.db")
        out=sqlite3.connect(filename)
        self.conn.backup(out)
        out.close()
        def get_conn():
            result=sqlite3.connect(filename,timeout=10)
            result.row_factory=sqlite3.Row
            return result
        return get_conn

    def test_background_creates_draft_only_after_human_approval(self):
        self._promote()
        with patch.object(FIRST,"get_conn",side_effect=self._on_disk()):
            with patch("agent_work_service.EC.check",return_value={
                  "result":"通过","mx_status":"ok","note":"verified"}):
                out=FIRST.run_once(limit=2)
                repeated=FIRST.run_once(limit=2)
            c=FIRST.get_conn()
            self.assertEqual(out["created_drafts"],1)
            self.assertEqual(repeated["created_drafts"],0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox WHERE status='awaiting_approval'").fetchone()[0],1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox WHERE status='sent'").fetchone()[0],0)
            c.close()

    def test_failed_email_check_cools_down_background_retry(self):
        self._promote()
        with patch.object(FIRST,"get_conn",side_effect=self._on_disk()):
            with patch("agent_work_service.EC.check",return_value={
                  "result":"无MX","mx_status":"none","note":"bad test email"}):
                first=FIRST.run_once(limit=2)
                again=FIRST.run_once(limit=2)
            self.assertEqual(first["processed"],1)
            self.assertEqual(first["created_drafts"],0)
            self.assertEqual(again["processed"],0)
