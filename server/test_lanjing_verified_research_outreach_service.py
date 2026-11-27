"""Offline safety checks for official-source contact-to-review funnel."""
import unittest
from unittest.mock import patch
import lanjing_verified_research_outreach_service as M


class SourceEligibilityTests(unittest.TestCase):
    def setUp(self):
        self.customer={"id":"CUS-TEST","domain":"www.examplebuyer.com","status":"待开发",
                       "excluded":0,"merged_into":None,"customer_type":"masterbatch"}
        self.contact={"source":"Agent官网研究:https://examplebuyer.com/contact",
                      "notes":"【Agent官网联系人候选】","email":"buyer@examplebuyer.com"}

    def test_only_official_hostname_passes(self):
        self.assertTrue(M._source_valid(self.contact,self.customer))
        self.assertFalse(M._source_valid({**self.contact,
            "source":"Agent官网研究:https://competitor.com/contact"},self.customer))
        self.assertFalse(M._source_valid({**self.contact,
            "source":"LinkedIn:https://examplebuyer.com"},self.customer))

    def test_first_touch_rejects_prior_relationship_claims(self):
        body=("Dear Team,\n\nI'm Alex from Qingdao Lanjing Chemical Co., Ltd. "
              "in China. Your website mentions masterbatch and polymer products; "
              "I would like to understand whether your team evaluates antioxidant "
              "or UV stabilizer suppliers. If appropriate, could you introduce "
              "the colleague who reviews new raw-material sourcing options? "
              "We can share technical documents on request.\n\nBest regards,")
        with patch.object(M.AIP,"provider_status",
                          return_value={"callable":True,"mode":"codex"}),\
             patch.object(M.AIP,"generate_initial_outreach",
                          return_value={"suggested_subject":"Lanjing introduction",
                            "suggested_body":body,"confidence":0.9,
                            "focus_products":[],"risk_flags":[]}),\
             patch.object(M.LBC,"provider_context",return_value={}):
            subject,body,origin=M._ai_first_touch_copy(
                None,self.customer,self.contact,
                warm_context={"full_historical_relationship":{
                    "historical_company":"LUOKE",
                    "explicit_customer_referral":{"known":False}}})
        self.assertEqual(origin,"ai_provider")
        self.assertIn("Qingdao Lanjing Chemical Co., Ltd.",body)
        self.assertIn("China",body)
        self.assertIn("Best regards,",body)
        self.assertNotIn("Luoke",body)
        self.assertNotIn("as discussed",body)
        self.assertNotIn("your previous",body.lower())
        self.assertIn("masterbatch",body)
        self.assertNotIn("USD",body)
        self.assertFalse(subject.lower().startswith("re:"))
        self.assertEqual(body.count("Best regards,"),1)

    def test_first_touch_provider_receives_auditable_selection_before_drafting(self):
        """Full synthetic provider boundary; no network, customer or send action."""
        warm={
            "full_historical_relationship":{
                "historical_company":"LUOKE",
                "explicit_customer_referral":{"known":False}},
            "product_matches":[{"basis":"documented_quote_or_sample"}],
            "allowed_products":[{"code":"HALS-770","category":"HALS"}],
            "evidence":[{"type":"official_website_research",
                         "source":"official first-party CRM research",
                         "url":"https://examplebuyer.com/stabilizers",
                         "summary":"Official product-page excerpt: HALS-770 light stabilizer"}],
        }
        seen={}
        def fake_writer(ctx):
            selection=ctx.get("buyer_product_decision") or {}
            self.assertEqual(selection.get("primary_product"),"HALS-770")
            self.assertEqual(selection["ranking"][0]["evidence"][0]["kind"],
                             "official_listing")
            self.assertFalse(selection["buyer_current_demand_assumed"])
            self.assertEqual(selection["send_permission"],"none")
            seen.update(selection)
            return {
                "suggested_subject":"HALS-770 additive supply from China",
                "suggested_body":(
                    "Dear Team, I'm Alex Li from Qingdao Lanjing Chemical Co., Ltd. "
                    "We specialize in sourcing and supplying polymer additives "
                    "from China, including HALS-770. Could a specification "
                    "comparison be useful for your future requirements? "
                    "I would be happy to check suitable options."),
                "confidence":0.9,"focus_products":["HALS-770"],"risk_flags":[],
                "draft_strategy":"Official product listing only; no confirmed buying need."
            }
        diagnostics={}
        policy={"product_policy":{"sellable_product_catalog":[
            {"code":"HALS-770","category":"HALS"}]}}
        with patch.object(M.AIP,"provider_status",return_value={
                "callable":True,"mode":"codex"}),\
             patch.object(M.AIP,"generate_initial_outreach",
                          side_effect=fake_writer),\
             patch.object(M.LBC,"provider_context",return_value=policy):
            subject,body,origin=M._ai_first_touch_copy(
                None,self.customer,self.contact,warm_context=warm,
                rejection_info=diagnostics)
        self.assertEqual(origin,"ai_provider")
        self.assertTrue(seen)
        self.assertEqual(diagnostics["buyer_product_decision"]["primary_product"],
                         "HALS-770")
        self.assertIn("no confirmed buying need",
                      diagnostics["buyer_product_provider_strategy"])
        self.assertIn("HALS-770",subject)
        self.assertIn("HALS-770",body)

    def test_first_touch_provider_override_is_saved_as_final_not_preliminary(self):
        """Synthetic regression matching the observed AO-1010/HALS-770 divergence."""
        warm={
            "full_historical_relationship":{
                "historical_company":"LUOKE",
                "explicit_customer_referral":{"known":False}},
            "product_matches":[{"basis":"documented_quote_or_sample"}],
            "allowed_products":[{"code":"AO-1010","category":"Antioxidant"},
                                {"code":"HALS-770","category":"HALS"}],
            "evidence":[{"type":"official_website_research",
                         "source":"official first-party CRM research",
                         "url":"https://examplebuyer.com/masterbatches",
                         "summary":"UV and antioxidant masterbatch product families"}],
        }
        def fake_writer(ctx):
            self.assertEqual(ctx["buyer_product_decision"]["primary_product"],
                             "AO-1010")
            return {
                "suggested_subject":"HALS-770 supply for synthetic masterbatch",
                "suggested_body":(
                    "Dear Team, I'm Alex Li from Qingdao Lanjing Chemical Co., Ltd. "
                    "We specialize in sourcing and supplying additives from China. "
                    "HALS-770 could be a supply option for future light-stabilizer "
                    "requirements. Would reviewing the available technical "
                    "documentation be useful?"),
                "confidence":0.9,"focus_products":["HALS-770"],"risk_flags":[],
                "draft_strategy":"New supplier-reported UV 770 government list is more "
                                 "specific than generic antioxidant masterbatch context.",
                "research":{"sources":[{
                    "title":"Synthetic regulatory document",
                    "url":"https://gov.example/uv770.pdf",
                    "finding":"Known-user list only; no verified import records."
                }]},
            }
        policy={"product_policy":{"sellable_product_catalog":[
            {"code":"AO-1010","category":"Antioxidant"},
            {"code":"HALS-770","category":"HALS"}]}}
        diagnostics={}
        with patch.object(M.AIP,"provider_status",return_value={
                "callable":True,"mode":"codex"}),\
             patch.object(M.AIP,"generate_initial_outreach",side_effect=fake_writer),\
             patch.object(M.LBC,"provider_context",return_value=policy):
            subject,body,origin=M._ai_first_touch_copy(
                None,self.customer,self.contact,warm_context=warm,
                rejection_info=diagnostics)
        self.assertEqual(origin,"ai_provider")
        self.assertIn("HALS-770",body)
        final=diagnostics["buyer_product_decision"]
        self.assertEqual(final["primary_product"],"HALS-770")
        self.assertEqual(final["pre_model_primary_product"],"AO-1010")
        self.assertEqual(final["provider_override"]["to"],"HALS-770")
        self.assertEqual(len(final["provider_claimed_sources"]),1)
        self.assertEqual(final["ranking"][0]["code"],"AO-1010")
        self.assertEqual(final["send_permission"],"none")

    def test_plain_cold_outreach_has_no_historical_customer_promise(self):
        with patch.object(M.AIP,"provider_status",
                          return_value={"callable":False,"mode":"codex"}),\
             patch.object(M.AIP,"generate_initial_outreach") as model:
            subject,body,origin=M._ai_first_touch_copy(
                None,{**self.customer,"customer_type":"polymer distributor"},
                {"name":None})
        self.assertEqual((subject,body,origin),
                         (None,None,"provider_unavailable"))
        model.assert_not_called()

    def test_sector_keyword_cannot_bypass_ai_buyer_verdict(self):
        with patch.object(M.POOL,"_rank",return_value=1),\
             patch("lanjing_retained_ai_fit_service.positive_review",
                   return_value=False):
            self.assertFalse(M._fit_for_first_touch(self.customer,self.contact,object()))
        with patch.object(M.POOL,"_rank",return_value=1),\
             patch("lanjing_retained_ai_fit_service.positive_review",
                   return_value=True):
            self.assertTrue(M._fit_for_first_touch(self.customer,self.contact,object()))
        self.assertFalse(M._fit_for_first_touch(self.customer,self.contact,None))

    def test_research_pending_not_dnc_still_queued_for_verification(self):
        import db,sqlite3
        conn=sqlite3.connect(':memory:')
        conn.row_factory=sqlite3.Row
        try:
            db.init_db(conn)
            conn.execute("""CREATE TABLE IF NOT EXISTS lanjing_history_links
                (lanjing_customer_id TEXT, legacy_customer_id TEXT)""")
            conn.execute("""INSERT INTO customers(id,name,domain,status,excluded)
                VALUES('CUS-PENDING','Fictional Films','films.example','待开发',0)""")
            conn.execute("""INSERT INTO lanjing_history_links VALUES
                ('CUS-PENDING','LEGACY-FICTIONAL')""")
            for suffix,dnd,note in [('NEW',0,M.HOLD_NOTE),('OLD',1,M.HOLD_NOTE),
                                    ('MANUAL',1,'explicit opt out')]:
                conn.execute("""INSERT INTO contacts(id,customer_id,email,
                    verify_result,is_do_not_send,verify_note,source)
                    VALUES(?, 'CUS-PENDING',?,'待核验',?,?,
                     'Agent官网研究:https://films.example/contact')""",
                    ('CON-'+suffix,suffix.lower()+'@films.example',dnd,note))
            conn.commit()
            with patch.object(M,'_customer_eligible',return_value=True):
                rows=M._rows(conn,unverified=True,limit=8)
            # One buyer per company; machine-pending sources are considered
            # for technical verification, while explicit DNC is excluded.
            self.assertEqual(len(rows),1)
            self.assertIn(rows[0][0]['id'],('CON-NEW','CON-OLD'))
        finally:
            conn.close()

    def test_research_hold_is_distinct_from_real_opt_out(self):
        self.assertEqual(M.HOLD_NOTE,"Agent官网研究候选；自动核验通过前禁止外发")
        self.assertIn("do not contact",M._REAL_OPT_OUT)


if __name__=="__main__":
    unittest.main()
