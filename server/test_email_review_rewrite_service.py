"""Synthetic no-provider/no-send tests for owner-triggered review rewriting."""
import json
import sqlite3
import unittest
from unittest.mock import patch

import db
import email_outbox_service as EOS
import email_review_rewrite_service as REWRITE
import communication_v2_quality_preview as PREVIEW
import luoke_business_context as LBC


class ReviewRewriteTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.cid="CUS-REWRITE-SYNTH"
        self.contact="CON-REWRITE-SYNTH"
        self.old="EML-REWRITE-SYNTH"
        self.task="TSK-REWRITE-SYNTH"
        self.conn.execute(
            """INSERT INTO customers(id,name,domain,country,status,excluded,owner_user_id,updated_at,profile_md)
               VALUES(?,?,?,'India','待开发',0,'usr_alex',?,
                      'Synthetic polymer UV stabilizer masterbatch products')""",
            (self.cid,"Synthetic Polymer Compounds","synthetic-polymers.example","2026-11-11 10:00:00"))
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role_class,email,
                 is_do_not_send,verify_result,verified_at)
               VALUES(?,?,?,'其他',?,0,'通过',?)""",
            (self.contact,self.cid,"Dana Chen","dana@synthetic-polymers.example",
             "2026-11-11 10:00:00"))
        self.conn.execute(
            """INSERT INTO crm_customer_intake(
                id,customer_id,owner_user_id,source,status,request_key,products_json,
                created_at,updated_at)
               VALUES('INT-REWRITE-SYNTH',?,'usr_alex','external_agent','created_hold',
                      'rewrite-synthetic',?,'2026-11-11','2026-11-11')""",
            (self.cid,json.dumps(["HALS-770","HALS-5050 (not available)"])))
        codes={x["code"] for x in self.conn.execute("SELECT code FROM products")}
        if "HALS-770" not in codes:
            self.conn.execute(
                "INSERT INTO products(code,name,category) VALUES('HALS-770','HALS-770','受阻胺光稳定剂')")
        found=self.conn.execute(
            "SELECT 1 FROM discovery_products WHERE product_code='HALS-770'").fetchone()
        if not found:
            self.conn.execute(
                "INSERT INTO discovery_products(product_code,category,is_active) "
                "VALUES('HALS-770','HALS',1)")
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,action,task_type,status,updated_at)
               VALUES(?,?,'Review synthetic AI development email',
                      'email_initial_outreach','open','2026-11-11 10:00:00')""",
            (self.task,self.cid))
        self.conn.execute(
            """INSERT INTO email_outbox(
                id,customer_id,contact_id,task_id,to_addr,subject,body_text,body_html,
                attachments_json,send_at_beijing,status,approval_status,
                created_at,updated_at,ai_provider)
               VALUES(?,?,?,?,'dana@synthetic-polymers.example',
                   'Generic antioxidant supply',?,'<p>generic antioxidants</p>',
                   '[]','2026-11-12 12:00','awaiting_approval',
                   'awaiting_approval','2026-11-11 10:00:00','2026-11-11 10:00:00','codex')""",
            (self.old,self.cid,self.contact,self.task,
             "Dear Dana, I supply generic antioxidants. Could we talk?"))
        old=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",(self.old,)).fetchone())
        self.expected_hash=EOS.compute_content_hash(old)
        self.conn.execute("UPDATE email_outbox SET content_hash=? WHERE id=?",
                          (self.expected_hash,self.old))
        self.conn.commit()
        self.patches=[
            patch.object(REWRITE.PERSONAL,"ai_sender_context",return_value=None),
            patch.object(REWRITE.PERSONAL,"freeze_new_draft",return_value={"changed":False}),
            patch.object(REWRITE.SV,"log_change",return_value=None),
        ]
        for p in self.patches:p.start()

    def tearDown(self):
        for p in reversed(self.patches):p.stop()
        self.conn.close()

    def draft(self,id):
        row=self.conn.execute("SELECT * FROM email_outbox WHERE id=?",(id,)).fetchone()
        return dict(row) if row else None

    def ai(self,ctx):
        self.assertEqual(ctx["review_rewrite"]["source_email_id"],self.old)
        self.assertIn("HALS-770",str(ctx["allowed_products"]))
        self.assertNotIn("HALS-5050",str(ctx["allowed_products"]))
        self.assertEqual(ctx["strategy"]["personalized_to_named_contact"],True)
        return {"suggested_subject":"HALS-770 for UV masterbatch formulations",
                "suggested_body":(
                    "Dear Dana, your company's UV stabilizer masterbatch products "
                    "caught my attention. I'm with Qingdao Lanjing Chemical, "
                    "and we can discuss HALS-770 as a potential "
                    "supply option. Would you consider reviewing its technical "
                    "documentation against your upcoming sourcing needs?"),
                "focus_products":["HALS-770"],"risk_flags":[]}

    def rewrite(self, provider=None, **changes):
        args=dict(actor="usr_alex",expected_hash=self.expected_hash,
                  request_id="rewrite-synthetic-001",guidance="Focus on HALS")
        args.update(changes)
        return REWRITE.rewrite(self.conn,self.old,
                               provider=provider or self.ai,**args)

    def test_success_creates_new_unapproved_and_archives_old(self):
        result=self.rewrite()
        self.assertTrue(result["ok"],result)
        new=self.draft(result["new_id"])
        old=self.draft(self.old)
        self.assertEqual(old["status"],"cancelled")
        # Both rows keep the historical task id; only the new row is active.
        # A partial unique index forbids two *active* drafts on one task.
        self.assertEqual(old["task_id"],self.task)
        self.assertEqual(new["task_id"],self.task)
        active=self.conn.execute(
            """SELECT id FROM email_outbox WHERE task_id=? AND
               status IN ('draft','awaiting_approval','approved','scheduled','sending')""",
            (self.task,)).fetchall()
        self.assertEqual([r[0] for r in active],[result["new_id"]])
        self.assertEqual(old["subject"],"Generic antioxidant supply")
        self.assertIn("HALS-770",new["body_text"])
        self.assertEqual(new["status"],"awaiting_approval")
        self.assertEqual(new["approval_status"],"awaiting_approval")
        self.assertIsNone(new["approved_at"])
        self.assertIsNone(new["approved_content_hash"])
        self.assertIsNone(new["send_at_beijing"])
        self.assertIsNone(new["email_mcp_msgid"])
        self.assertIsNone(new["smtp_message_id"])
        self.assertIsNone(new["scheduled_at"])
        self.assertIsNone(new["sent_at"])
        self.assertEqual(new["attachments_json"],old["attachments_json"])
        self.assertEqual(EOS.compute_content_hash(new),new["content_hash"])
        meta=json.loads(new["ai_metadata_json"])
        self.assertEqual(meta["review_rewrite"]["source_email_id"],self.old)
        self.assertEqual(meta["review_rewrite"]["user_guidance"],"Focus on HALS")
        self.assertEqual(meta["review_rewrite_impact"]["version"],"rewrite-impact-v1")
        self.assertEqual(meta["review_rewrite_impact"]["draft_product_codes"],["HALS-770"])
        self.assertFalse(meta["review_rewrite_impact"]["same_product_focus"])
        self.assertFalse(
            meta["review_rewrite_impact"]["new_provider_sources_independently_verified"])

    def _setup_category_to_catalogue_first_touch(self):
        """Exact regression of the PROVIDER-EXIM issue: generic rewrite lost
        seller's authorized UV/HALS grades although the buyer has no SKUs.
        """
        self.conn.execute(
            """UPDATE customers SET source_primary='Customer Intake',
               notes='Supplier research: polyethylene bags film packaging manufacturing'
               WHERE id=?""",(self.cid,))
        self.conn.execute(
            "UPDATE crm_customer_intake SET products_json=? WHERE id='INT-REWRITE-SYNTH'",
            (json.dumps(["UV absorbers for film","HALS light stabilizers"]),))
        for code,alias,category in (
            ("BP-12","UV-531","紫外线吸收剂"),
            ("HALS-944","","受阻胺光稳定剂"),
            ("HALS-622","","受阻胺光稳定剂")):
            if not self.conn.execute(
                "SELECT 1 FROM products WHERE code=?",(code,)).fetchone():
                self.conn.execute(
                    "INSERT INTO products(code,name,category,aliases) VALUES(?,?,?,?)",
                    (code,code,category,alias))
            else:
                if alias:
                    self.conn.execute(
                        "UPDATE products SET aliases=? WHERE code=?",(alias,code))
            public="UV-531" if code=="BP-12" else code
            self.conn.execute(
                """INSERT INTO discovery_products(product_code,category,is_active)
                   VALUES(?, 'UV/HALS',1)
                   ON CONFLICT(product_code) DO UPDATE SET is_active=1""",
                (public,))
        self.conn.execute(
            """INSERT INTO crm_intake_research_jobs
               (id,intake_id,customer_id,status,due_at,created_at,
                updated_at,result_json)
               VALUES('IRJ-REWRITE-PORTFOLIO','INT-REWRITE-SYNTH',?,'done',
                  '2026-11-11 11:00:00','2026-11-11 11:00:00',
                  '2026-11-11 11:00:00',?)""",
            (self.cid,json.dumps({"official_findings":[{
                "site":"https://synthetic-polymers.example/about",
                "application_page_excerpts":[
                    {"source_url":"https://synthetic-polymers.example/about",
                     "excerpt":"We manufacture polyethylene bags and film packaging for various industries."}],
            }]})))
        self.conn.commit()

    def test_blank_guidance_rewrite_autonomously_includes_relevant_seller_catalogue(self):
        self._setup_category_to_catalogue_first_touch()
        observed={}
        def provider(context):
            observed.update(context)
            self.assertEqual(context["review_rewrite"]["user_guidance"],"")
            examples=context["supplier_catalogue_examples"]
            self.assertIn("UV-531",[x["public_grade"] for x in examples])
            self.assertTrue(any(x["public_grade"].startswith("HALS-") for x in examples))
            self.assertIn("BP-12",[x["code"] for x in context["allowed_products"]])
            self.assertFalse(any(x["buyer_usage_confirmed"] for x in examples))
            return {
                "suggested_subject":"UV and HALS supply for polyethylene bags",
                "suggested_body":(
                    "Dear Dana, Qingdao Lanjing Chemical supplies UV absorbers "
                    "and light stabilizers for polyethylene packaging. Our range "
                    "includes UV-531 (BP-12), HALS-944 and HALS-622. "
                    "Would these additive types be relevant to your purchasing? "
                    "I can share technical data and discuss supply options."),
                "focus_products":["UV-531","HALS-944","HALS-622"],
                "draft_strategy":"Seller product range, no buyer grade proof.",
                "risk_flags":[],
            }
        result=self.rewrite(provider=provider,guidance="")
        self.assertTrue(result["ok"])
        new=self.draft(result["new_id"])
        self.assertEqual(new["status"],"awaiting_approval")
        self.assertIn("UV-531",new["body_text"])
        self.assertIn("HALS-944",new["body_text"])
        self.assertIn("HALS-622",new["body_text"])
        self.assertIsNone(new["approved_at"])
        self.assertIsNone(new["scheduled_at"])
        self.assertIsNone(new["sent_at"])
        self.assertEqual(self.draft(self.old)["status"],"cancelled")
        meta=json.loads(new["ai_metadata_json"])
        self.assertIn("UV-531",
            meta["grounded_copy_evidence"]["supplier_catalog_portfolio_codes"])
        self.assertEqual(len(meta["supplier_catalogue_examples"]),3)
        self.assertEqual(meta["buyer_product_decision"]["primary_product"],"BP-12")
        self.assertEqual(EOS.mandatory_ai_source_errors(new,self.conn),[])

    def test_empty_allowed_products_does_not_veto_real_lanjing_grade(self):
        # Reproduces failure mode: CRM cannot infer buyer exact grade,
        # yet seller can truthfully introduce a real catalogue product.
        self.conn.execute("UPDATE crm_customer_intake SET products_json='[]' "
                          "WHERE id='INT-REWRITE-SYNTH'")
        self.conn.execute(
            "INSERT OR IGNORE INTO products(code,name,category) "
            "VALUES('HALS-944','HALS-944','HALS')")
        self.conn.commit()
        def provider(ctx):
            # A category recommender may offer related HALS candidates
            # even without explicit buyer-grade confirmation.
            self.assertIn("HALS-944",
                [x["code"] for x in ctx["seller_catalogue"]])
            return {
                "suggested_subject":"Light stabilizer supply for polymer compounding",
                "suggested_body":(
                    "Dear Dana, I am Alex Li from Qingdao Lanjing Chemical. "
                    "We supply polymer light stabilizers, including HALS-944, "
                    "as a potential sourcing option for your masterbatch "
                    "business. Would it be helpful to share product information "
                    "and discuss your technical requirements?"),
                "focus_products":["HALS-944"],"risk_flags":[],
            }
        result=self.rewrite(provider=provider,guidance="")
        draft=self.draft(result["new_id"])
        self.assertIn("HALS-944",draft["body_text"])
        self.assertEqual(draft["approval_status"],"awaiting_approval")
        self.assertIsNone(draft["sent_at"])
        self.assertEqual(EOS.mandatory_ai_source_errors(draft,self.conn),[])

    def test_empty_shortlist_still_rejects_nonexistent_product(self):
        self.conn.execute("UPDATE crm_customer_intake SET products_json='[]' "
                          "WHERE id='INT-REWRITE-SYNTH'")
        self.conn.commit()
        def provider(ctx):
            self.assertEqual(ctx["allowed_products"],[])
            return {
                "suggested_subject":"UV light stabilizer supply",
                "suggested_body":(
                    "Dear Dana, Qingdao Lanjing Chemical can supply "
                    "HALS-9999 for your masterbatch business. "
                    "Would you like the technical sheet and a supply quote?"),
                "focus_products":["HALS-9999"],"risk_flags":[],
            }
        with self.assertRaises(REWRITE.RewriteError):
            self.rewrite(provider=provider,guidance="")
        self.assertEqual(self.draft(self.old)["status"],"awaiting_approval")
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_outbox WHERE customer_id=?",
            (self.cid,)).fetchone()[0],1)

    def test_blank_guidance_generic_rewrite_is_soft_quality_advisory(self):
        self._setup_category_to_catalogue_first_touch()
        def generic(context):
            self.assertTrue(context["supplier_catalogue_examples"])
            return {
                "suggested_subject":"UV additives for PE packaging",
                "suggested_body":(
                    "Dear Dana, Qingdao Lanjing Chemical supplies polymer additives for bags and film. "
                    "Do you use UV absorbers or light stabilizers? "
                    "Please let us know if you would like to see our range."),
                "focus_products":[],"risk_flags":[],
            }
        result=self.rewrite(provider=generic,guidance="")
        self.assertTrue(result["ok"])
        new=self.draft(result["new_id"])
        self.assertEqual(new["status"],"awaiting_approval")
        self.assertEqual(new["approval_status"],"awaiting_approval")
        meta=json.loads(new["ai_metadata_json"])
        self.assertTrue(meta["seller_portfolio_quality_advisory"])
        self.assertIsNone(new["sent_at"])
        self.assertEqual(self.draft(self.old)["status"],"cancelled")

    def test_weak_subject_kept_as_advice_not_replaced_by_generic_template(self):
        from first_touch_subject_policy import subject_quality_advisories
        result=self.rewrite(provider=lambda ctx:{
            "suggested_subject":"Lanjing introduction",
            "suggested_body":(
                "Dear Dana, Qingdao Lanjing Chemical offers polymer additives "
                "for masterbatch production, including HALS-770. "
                "I'd be glad to discuss your current purchasing priorities "
                "and see whether we can provide a relevant supply option."),
            "focus_products":["HALS-770"],"risk_flags":[]},guidance="")
        row=self.draft(result["new_id"])
        self.assertEqual(row["subject"],"Lanjing introduction")
        meta=json.loads(row["ai_metadata_json"])
        self.assertIn("subject_generic_commercial_intro",
                      meta["subject_editorial_advisories"])
        self.assertEqual(meta["subject_editorial_advisories"],
                         subject_quality_advisories(row["subject"]))
        preview=PREVIEW.review(self.conn,row,as_of="2026-11-12T12:00:00+08:00")
        notices=(preview["human_voice_quality"]["notices"])
        self.assertTrue(any(x["code"]==
                            "subject:subject_generic_commercial_intro"
                            for x in notices))
        self.assertTrue(preview["human_voice_quality"]
                        ["no_approval_or_dispatch_authority"])
        self.assertEqual(row["approval_status"],"awaiting_approval")
        self.assertIsNone(row["sent_at"])

    def test_misleading_new_thread_subject_corrected_but_no_canned_company_title(self):
        result=self.rewrite(provider=lambda ctx:{
            "suggested_subject":"HALS-770 sourcing enquiry",
            "suggested_body":(
                "Dear Dana, Qingdao Lanjing Chemical supplies HALS-770 "
                "for polymer stabilizer applications. "
                "I'd welcome the chance to discuss your current material "
                "requirements and potential supply options."),
            "focus_products":["HALS-770"],"risk_flags":[]},guidance="")
        row=self.draft(result["new_id"])
        self.assertEqual(row["subject"],"HALS-770 supply")
        self.assertNotIn("| Qingdao Lanjing Chemical",row["subject"])
        self.assertEqual(row["approval_status"],"awaiting_approval")
        self.assertIsNone(row["sent_at"])

    def test_rewrite_same_product_has_explicit_no_improvement_claim(self):
        self.conn.execute(
            "UPDATE email_outbox SET subject='HALS-770 supply for masterbatch',"
            "body_text=? WHERE id=?",
            ("Dear Dana, I'm Alex Li from Qingdao Lanjing Chemical. "
             "We supply HALS-770 for possible stabilization applications. "
             "Could you share the specification you need?",self.old))
        original=self.draft(self.old)
        self.expected_hash=EOS.compute_content_hash(original)
        self.conn.execute(
            "UPDATE email_outbox SET content_hash=? WHERE id=?",
            (self.expected_hash,self.old))
        self.conn.commit()
        got=self.rewrite(provider=lambda ctx: {
            "suggested_subject":"HALS-770 sourcing for UV masterbatch",
            "suggested_body":(
                "Dear Dana, I'm Alex Li from Qingdao Lanjing Chemical. "
                "We supply HALS-770 as a possible source for polymer "
                "stabilizers. Would you like to compare available "
                "specifications for a new supplier?"),
            "focus_products":["HALS-770"],"risk_flags":[],
            "draft_strategy":"Same supplier product focus; only wording changed."
        },guidance="")
        draft=self.draft(got["new_id"])
        impact=json.loads(draft["ai_metadata_json"])["review_rewrite_impact"]
        self.assertEqual(impact["original_product_codes"],["HALS-770"])
        self.assertEqual(impact["draft_product_codes"],["HALS-770"])
        self.assertTrue(impact["same_product_focus"])
        self.assertIn("实质改善",impact["description"])
        self.assertEqual(draft["status"],"awaiting_approval")
        self.assertIsNone(draft["sent_at"])

    def test_buying_evidence_selects_product_and_survives_real_draft_preview(self):
        """End-to-end synthetic acceptance: CRM facts -> AI input -> EML -> preview.

        The Provider callback is a fake, never a live call or client email.
        """
        self.conn.execute(
            "INSERT INTO products(code,name,category) "
            "VALUES('AO-168','AO-168','Antioxidant')")
        self.conn.execute(
            "UPDATE crm_customer_intake SET products_json=? WHERE id='INT-REWRITE-SYNTH'",
            (json.dumps(["AO-168","HALS-770"]),))
        self.conn.execute(
            "INSERT INTO prospect_candidates(id,company_name,crm_customer_id) "
            "VALUES('PRO-SYNTH-BUYER','Synthetic Polymer Compounds',?)",
            (self.cid,))
        self.conn.execute(
            """INSERT INTO prospect_evidence(
                   id,candidate_id,evidence_type,source_url,metadata_json,
                   observed_at,created_at)
               VALUES('EV-SYNTH-TRADE','PRO-SYNTH-BUYER',
                   'manual_trade_public','https://synthetic-trade.example/shipment/1',
                   ?,'2021-06-14','2026-11-11')""",
            (json.dumps({"relation":"importer",
                         "product_description":"AO-168 antioxidant 250kg",
                         "shipment_date":"2021-06-14"}),))
        self.conn.commit()
        observed={}
        def provider(ctx):
            decision=ctx["buyer_product_decision"]
            observed.update(decision)
            self.assertEqual(decision["primary_product"],"AO-168")
            self.assertEqual(decision["ranking"][0]["evidence"][0]["kind"],
                             "historical_trade")
            self.assertEqual(decision["ranking"][0]["evidence"][0]["event_date"],
                             "2021-06-14")
            self.assertTrue(any(x["code"]=="HALS-770"
                                for x in decision["comparisons"]))
            self.assertFalse(decision["buyer_current_demand_assumed"])
            return {
                "suggested_subject":"Antioxidant AO-168 supply options",
                "suggested_body":(
                    "Dear Dana, I'm Alex Li from Qingdao Lanjing Chemical. "
                    "We specialize in sourcing and supplying polymer "
                    "additives from China, including AO-168. "
                    "Would a comparison of available specifications be "
                    "useful for future requirements? We can check "
                    "technical documents and commercial terms if needed."),
                "focus_products":["AO-168"],"risk_flags":[],
                "draft_strategy":"Lead with historical AO-168 evidence, do not "
                                 "claim the synthetic buyer is currently ordering."
            }
        result=self.rewrite(provider=provider,guidance="")
        original=self.draft(self.old)
        newer=self.draft(result["new_id"])
        meta=json.loads(newer["ai_metadata_json"])
        self.assertEqual(original["status"],"cancelled")
        self.assertEqual(newer["status"],"awaiting_approval")
        self.assertEqual(newer["approval_status"],"awaiting_approval")
        self.assertIsNone(newer["send_at_beijing"])
        self.assertIsNone(newer["smtp_message_id"])
        self.assertEqual(meta["buyer_product_decision"]["primary_product"],"AO-168")
        self.assertIn("historical AO-168 evidence",
                      meta["buyer_product_provider_strategy"])
        self.assertEqual(newer["content_hash"],EOS.compute_content_hash(newer))
        preview=PREVIEW.review(self.conn,newer,as_of="2026-11-12T12:00:00+08:00")
        self.assertEqual(preview["buyer_product_decision"]["primary_product"],
                         "AO-168")
        self.assertEqual(preview["buyer_product_alignment"],"named_in_draft")
        self.assertEqual(preview["send_permission"],"none")
        self.assertFalse(preview["approval_granted"])

    def test_provider_override_reconciles_saved_selection_and_review(self):
        self.conn.execute(
            "INSERT OR IGNORE INTO products(code,name,category) "
            "VALUES('AO-1010','AO-1010','Antioxidant')")
        self.conn.execute(
            "UPDATE crm_customer_intake SET products_json=? WHERE id='INT-REWRITE-SYNTH'",
            (json.dumps(["AO-1010","HALS-770"]),))
        self.conn.commit()
        def provider(ctx):
            initial=ctx["buyer_product_decision"]
            self.assertEqual(initial["primary_product"],"AO-1010")
            return {
                "suggested_subject":"HALS-770 supply for UV masterbatch",
                "suggested_body":(
                    "Dear Dana, I'm Alex Li from Qingdao Lanjing Chemical. "
                    "We specialize in sourcing and supplying polymer additives "
                    "from China, including HALS-770. Would a comparison of "
                    "available technical specifications be useful for future "
                    "light stabilizer requirements?"),
                "focus_products":["HALS-770"],"risk_flags":[],
                "draft_strategy":"A UV 770 government investigation list suggests "
                                 "a possible business connection, not a purchase.",
                "research":{"sources":[{
                    "url":"https://example.gov/synthetic-uv770.pdf",
                    "title":"Synthetic policy listing",
                    "finding":"No confirmed shipment or current sourcing."
                }]},
            }
        result=self.rewrite(provider=provider,guidance="")
        new=self.draft(result["new_id"])
        frozen=json.loads(new["ai_metadata_json"])["buyer_product_decision"]
        self.assertEqual(frozen["pre_model_primary_product"],"AO-1010")
        self.assertEqual(frozen["primary_product"],"HALS-770")
        self.assertEqual(frozen["provider_override"]["to"],"HALS-770")
        self.assertEqual(len(frozen["provider_claimed_sources"]),1)
        self.assertEqual(frozen["ranking"][0]["code"],"AO-1010")
        self.assertEqual(new["status"],"awaiting_approval")
        self.assertIsNone(new["approved_at"])
        self.assertIsNone(new["send_at_beijing"])
        preview=PREVIEW.review(self.conn,new,as_of="2026-11-12T12:00:00+08:00")
        self.assertEqual(preview["buyer_product_decision"]["primary_product"],
                         "HALS-770")
        self.assertEqual(preview["buyer_product_alignment"],"named_in_draft")
        self.assertEqual(preview["send_permission"],"none")

    def test_duplicate_request_returns_existing_without_second_provider(self):
        a=self.rewrite()
        b=self.rewrite(provider=lambda c:self.fail("unexpected second model call"))
        self.assertTrue(b["already_exists"])
        self.assertEqual(a["new_id"],b["new_id"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],2)

    def test_provider_failure_preserves_original(self):
        def fail(_):raise TimeoutError("simulated provider timeout")
        with self.assertRaises(REWRITE.RewriteError):
            self.rewrite(provider=fail)
        self.assertEqual(self.draft(self.old)["status"],"awaiting_approval")
        self.assertEqual(self.draft(self.old)["task_id"],self.task)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_hash_conflict_does_not_invoke_provider(self):
        with self.assertRaises(REWRITE.RewriteError):
            self.rewrite(expected_hash="0"*64,provider=lambda _:self.fail("called"))
        self.assertEqual(self.draft(self.old)["status"],"awaiting_approval")

    def test_concurrent_change_prevents_swap(self):
        def mutate(ctx):
            self.conn.execute(
                "UPDATE email_outbox SET subject='human edits now',updated_at='2026-11-11 11:30:00' WHERE id=?",
                (self.old,))
            self.conn.commit()
            return self.ai(ctx)
        with self.assertRaises(REWRITE.RewriteError):
            self.rewrite(provider=mutate)
        self.assertEqual(self.draft(self.old)["status"],"awaiting_approval")
        self.assertEqual(self.draft(self.old)["task_id"],self.task)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_unverified_grade_rejected_without_old_change(self):
        def bad(ctx):
            return {"suggested_subject":"HALS-5050 sourcing options",
                    "suggested_body":(
                        "Dear Dana, I would like to offer HALS-5050 as an "
                        "available product. Please send your purchase order "
                        "today so we can arrange a supply quotation."),
                    "focus_products":["HALS-5050"],"risk_flags":[]}
        with self.assertRaises(REWRITE.RewriteError):
            self.rewrite(provider=bad)
        self.assertEqual(self.draft(self.old)["status"],"awaiting_approval")

    def test_approved_and_scheduled_are_ineligible(self):
        for status in ("approved","scheduled","sent"):
            with self.subTest(status=status):
                self.conn.execute("UPDATE email_outbox SET status=? WHERE id=?",
                                  (status,self.old))
                self.conn.commit()
                with self.assertRaises(REWRITE.RewriteError):
                    self.rewrite(provider=lambda _:self.fail("called"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_threaded_reply_preserves_real_parent(self):
        self.conn.execute(
            """INSERT INTO email_inbound(
                id,customer_id,imap_folder,imap_uidvalidity,imap_uid,
                references_json,cc_json,body_truncated,attachments_json,kind,match_status,
                message_id,from_addr,to_json,
                subject,body_text,body_html,received_at_bj)
               VALUES('INB-SYNTH',?,'INBOX','1',123,
                 '[]','[]',0,'[]','customer','matched',
                 '<inbound-synth@example.test>',
                 'dana@synthetic-polymers.example',
                 '["alex@lanjingchemical.com"]','Need HALS samples',
                 'Can you share samples?','<p>Can you share samples?</p>',
                 '2026-11-10 09:00:00')""",(self.cid,))
        self.conn.execute(
            """UPDATE email_outbox SET reply_to_inbound_id='INB-SYNTH',
               in_reply_to='<inbound-synth@example.test>' WHERE id=?""",(self.old,))
        mail=self.draft(self.old)
        self.expected_hash=EOS.compute_content_hash(mail)
        self.conn.execute("UPDATE email_outbox SET content_hash=? WHERE id=?",
                          (self.expected_hash,self.old))
        self.conn.commit()
        result=self.rewrite(provider=lambda ctx: {
            "suggested_subject":"Re: Need HALS samples",
            "suggested_body":(
                "Dear Dana, thank you for contacting us about the samples. "
                "We can discuss grade HALS-770. Could you confirm your "
                "required grade specification and sample quantity?"),
            "focus_products":["HALS-770"],"risk_flags":[]})
        new=self.draft(result["new_id"])
        self.assertEqual(new["in_reply_to"],"<inbound-synth@example.test>")
        self.assertEqual(json.loads(new["references_json"]),
                         ["<inbound-synth@example.test>"])
        self.assertIn("Original Message",new["body_text"])
        self.assertIn("Can you share samples?",new["body_text"])
        self.assertIn("gmail_quote",new["body_html"])


    def test_invented_current_customer_use_is_rejected(self):
        def false_claim(ctx):
            return {"suggested_subject":"HALS-770 for UV masterbatch",
                "suggested_body":(
                    "Dear Dana, I'm with Qingdao Lanjing Chemical. "
                    "Your company currently imports HALS-770 from China. "
                    "Would you like to place another order with us today?"),
                "focus_products":["HALS-770"],"risk_flags":[]}
        with self.assertRaises(REWRITE.RewriteError):
            self.rewrite(provider=false_claim)
        self.assertEqual(self.draft(self.old)["status"],"awaiting_approval")

    def test_first_touch_current_purchase_question_creates_review_draft(self):
        """Question that caused the real EML-0434 409 is not a purchase claim."""
        def provider(ctx):
            return {"suggested_subject":"HALS-770 supply for UV masterbatch",
                "suggested_body":(
                    "Dear Dana, I'm Alex Li from Qingdao Lanjing Chemical. "
                    "We specialize in sourcing and supplying additives from China, "
                    "including HALS-770. For an initial supplier review, we can "
                    "check which technical documents are available against your "
                    "requirements. Does your team currently purchase HALS-770, "
                    "and if so, which specification would an additional source "
                    "need to meet?"),
                "focus_products":["HALS-770"],"risk_flags":[]}
        result=self.rewrite(provider=provider,guidance="")
        self.assertTrue(result["ok"])
        new=self.draft(result["new_id"])
        self.assertIn("Does your team currently purchase HALS-770",new["body_text"])
        self.assertEqual(self.draft(self.old)["status"],"cancelled")
        self.assertEqual(new["status"],"awaiting_approval")
        self.assertIsNone(new["approved_at"])
        self.assertIsNone(new["send_at_beijing"])
        self.assertIsNone(new["smtp_message_id"])

    def test_unverified_customer_usage_conditional_is_not_an_assertion(self):
        self.assertFalse(REWRITE._asserts_unverified_buyer_current_use(
            "If your team currently uses HALS-770, we could check its specifications."))
        self.assertFalse(REWRITE._asserts_unverified_buyer_current_use(
            "May I ask whether your company currently imports AO-168?"))
        self.assertFalse(REWRITE._asserts_unverified_buyer_current_use(
            "Do you currently buy HALS-770, or do you source another grade?"))

    def test_question_cannot_hide_unverified_customer_purchase_statement(self):
        for body in (
            "Your team currently purchases HALS-770. Does this sound useful?",
            "Our records show your company currently imports HALS-770. "
            "Would you like more information?",
            "Your team currently buys HALS-770, is that correct?",
            "I know your company uses AO-1010; could we discuss HALS-770?",
        ):
            with self.subTest(body=body):
                self.assertTrue(REWRITE._asserts_unverified_buyer_current_use(body))

    def test_contact_edit_during_generation_prevents_swap(self):
        def changed(ctx):
            self.conn.execute(
                "UPDATE contacts SET role='R&D Director' WHERE id=?",
                (self.contact,))
            self.conn.commit()
            return self.ai(ctx)
        with self.assertRaises(REWRITE.RewriteError):
            self.rewrite(provider=changed)
        self.assertEqual(self.draft(self.old)["status"],"awaiting_approval")
        self.assertEqual(self.draft(self.old)["task_id"],self.task)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_sequential_rewrite_uses_new_approval_version(self):
        first=self.rewrite()
        current=self.draft(first["new_id"])
        next_result=REWRITE.rewrite(
            self.conn,first["new_id"],actor="usr_alex",
            expected_hash=current["content_hash"],
            request_id="rewrite-synthetic-002",
            guidance="Use a shorter subject",
            provider=lambda ctx: {
                "suggested_subject":"HALS-770 supply for masterbatches",
                "suggested_body":(
                    "Dear Dana, this is Qingdao Lanjing Chemical. I noticed "
                    "your UV masterbatch portfolio and would like to introduce "
                    "HALS-770 as a possible supplier option. Would you be "
                    "interested in technical documentation or a quotation?"),
                "focus_products":["HALS-770"],"risk_flags":[],
            })
        final=self.draft(next_result["new_id"])
        self.assertEqual(self.draft(self.old)["status"],"cancelled")
        self.assertEqual(self.draft(first["new_id"])["status"],"cancelled")
        self.assertEqual(final["status"],"awaiting_approval")
        self.assertEqual(
            json.loads(final["ai_metadata_json"])["review_rewrite"]["source_email_id"],
            first["new_id"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],3)

    def test_freeze_failure_rolls_back_old_and_new(self):
        with patch.object(REWRITE.PERSONAL,"freeze_new_draft",
                          side_effect=RuntimeError("synthetic binding failure")):
            with self.assertRaises(RuntimeError):
                self.rewrite()
        self.assertEqual(self.draft(self.old)["status"],"awaiting_approval")
        self.assertEqual(self.draft(self.old)["task_id"],self.task)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_unverified_contact_rewrite_does_not_clear_dnc(self):
        self.conn.execute("UPDATE contacts SET is_do_not_send=1 WHERE id=?",
                          (self.contact,))
        self.conn.commit()
        result=self.rewrite()
        self.assertEqual(self.draft(result["new_id"])["status"],"awaiting_approval")
        self.assertEqual(self.conn.execute(
            "SELECT is_do_not_send FROM contacts WHERE id=?",
            (self.contact,)).fetchone()[0],1)

    def test_source_data_snapshot_contains_policy_revision(self):
        found=[]
        def provider(ctx):
            found.append(ctx["review_rewrite"])
            return self.ai(ctx)
        self.rewrite(provider=provider)
        self.assertRegex(found[0]["policy_revision"],r"^[a-f0-9]{20}$")
        self.assertEqual(found[0]["user_guidance"],"Focus on HALS")

if __name__=="__main__":
    unittest.main()
