"""Offline contracts for evidence-grounded first touch. No live lookups/sends."""
import json
import sqlite3
import unittest
from unittest.mock import patch

import db
import first_touch_evidence_brief as B
import lanjing_verified_research_outreach_service as OUT


class ResearchToWritingTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.db.row_factory=sqlite3.Row
        db.init_db(self.db)
        # Populate real supplier-side grade master in test; discovery-only
        # buyer-research candidates no longer grant product-supply authority.
        for code in ("AO-1010","AO-168","AO-1076","6PPD"):
            self.db.execute(
                "INSERT OR IGNORE INTO products(code,name,category) "
                "VALUES(?,?,?)",(code,code,"Antioxidant"))
        self.db.execute("""INSERT INTO customers(id,name,domain,status,excluded)
             VALUES('CUS-FICTION','Fictional Piping','fictionalpipes.example','待开发',0)""")
        self.db.execute("""INSERT INTO crm_customer_intake(
             id,customer_id,owner_user_id,request_key,source,status,created_at,updated_at)
             VALUES('INT-FAKE','CUS-FICTION','usr_alex','synthetic-one','manual','accepted','2026-11-10','2026-11-10')""")
        source={
            "status":"contact_candidate_pending_verification",
            "official_findings":[{
                "site":"https://fictionalpipes.example/about",
                "application_page_excerpts":[{
                    "source_url":"https://fictionalpipes.example/products",
                    "excerpt":"Fictional Pipes Ltd manufactures polyethylene HDPE pipes "
                              "and fittings by extrusion for infrastructure."}],
                "product_matches":[
                    {"product_code":"AO-1010","match_type":"medium",
                     "evidence":[{"source_url":"https://fictionalpipes.example/products",
                                  "matched_terms":["polyethylene"]}]},
                    {"product_code":"AO-168","match_type":"medium",
                     "evidence":[{"source_url":"https://fictionalpipes.example/products",
                                  "matched_terms":["polyethylene","PVC"]}]},
                    {"product_code":"HALS-770","match_type":"medium",
                     "evidence":[{"source_url":"https://untrusted-supplier.example/about",
                                  "matched_terms":["polyethylene"]}]}
                ]}]}
        self.db.execute("""INSERT INTO crm_intake_research_jobs
            (id,intake_id,customer_id,status,attempts,due_at,result_json,created_at,updated_at)
            VALUES('IRJ-FAKE','INT-FAKE','CUS-FICTION','done',1,
                   '2026-11-10',?,'2026-11-10','2026-11-10')""",
            (json.dumps(source),))
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_explicit_prefixed_card_grade_is_tentative_seller_offer_without_website(self):
        # Company website is unknown. The customer's *old card* nominated
        # an additive as a prospective SUPPLIER offer, not as present demand.
        self.db.execute(
            "UPDATE customers SET domain=NULL WHERE id='CUS-FICTION'")
        self.db.execute(
            """UPDATE crm_customer_intake SET status='created_hold',
               source='external_agent',products_json=?
               WHERE customer_id='CUS-FICTION'""",
            (json.dumps(["Antioxidant AO-168"]),))
        row={
            "customer_id":"CUS-FICTION","contact_id":"CON-SYNTH",
            "ai_provider":"codex",
            "subject":"AO-168 antioxidant supply introduction",
            "body_text":(
                "We specialize in sourcing and supplying polymer "
                "additives from China, including AO-168. "
                "Would it be relevant to discuss supply options?"
            ),
            "ai_metadata_json":json.dumps({
                "trial_inquiry_only":True,
                "grounded_copy_evidence":{
                    "seller_offer_candidates":["AO-168"],
                    "preselected_offer_policy":
                        "owner_intake_tentative_supplier_offer_v1",
                    "preselected_offer_codes":["AO-168"],
                    "official_application_terms":[],
                },
            },ensure_ascii=False),
        }
        with patch("luoke_business_context.allowed_products",
                   return_value=[{"code":"AO-168","category":"Antioxidants"}]):
            self.assertEqual(B.approval_grade_errors(self.db,row),[])
            # Source recommendation metadata may be blank; a genuine seller
            # grade may still be introduced without claiming buyer use.
            self.db.execute(
                "UPDATE crm_customer_intake SET products_json='[]' "
                "WHERE customer_id='CUS-FICTION'")
            self.assertEqual(B.approval_grade_errors(self.db,row),[])
            row["body_text"]="Your company currently uses AO-168."
            self.assertEqual(B.approval_grade_errors(self.db,row),[])

    def test_official_research_parsing_unavailable_is_not_a_seller_offer_gate(self):
        row={"customer_id":"CUS-FICTION","ai_provider":"codex",
             "subject":"AO-168 supply",
             "body_text":"We supply AO-168 and can share specifications if relevant.",
             "ai_metadata_json":json.dumps({"trial_inquiry_only":True,
                     "grounded_copy_evidence":{
                       "official_application_terms":["unverified"],
                       "seller_offer_candidates":[]}})}
        # An owner can honestly offer a genuine seller SKU even when
        # reconstructed company official research is unavailable.
        with patch.object(B,"from_research",side_effect=ValueError("bad JSON")):
            self.assertEqual(B.approval_grade_errors(self.db,row),[])
        row["body_text"]="We supply AO-9999."
        self.assertTrue(B.approval_grade_errors(self.db,row))

    def test_blank_ai_shortlist_allows_true_seller_grade_but_not_fake_buyer_purchase(self):
        row={"customer_id":"CUS-FICTION","ai_provider":"codex",
             "subject":"AO-168 antioxidant supply for compounds",
             "body_text":"We supply AO-168 as a possible sourcing option.",
             "ai_metadata_json":json.dumps({
                 "trial_inquiry_only":True,
                 "grounded_copy_evidence":{
                    "seller_offer_candidates":[],
                    "official_application_terms":[]}})}
        self.assertEqual(B.approval_grade_errors(self.db,row),[])
        row["body_text"]="Your company currently buys AO-168."
        self.assertEqual(B.approval_grade_errors(self.db,row),[])
        row["body_text"]="We supply AO-9999."
        self.assertTrue(B.approval_grade_errors(self.db,row))

    def test_official_structured_clues_pass_through_without_purchase_claim(self):
        result=B.from_research(self.db,"CUS-FICTION","fictionalpipes.example")
        self.assertEqual(result["source_quality"],"application_evidence")
        self.assertTrue({"polyethylene","PVC","HDPE","pipes"}.issubset(
            set(result["application_terms"])))
        self.assertEqual([x["code"] for x in result["application_fit_products"]],
                         ["AO-1010","AO-168"])
        self.assertTrue(all(x["url"].startswith("https://fictionalpipes.example")
                            for x in result["evidence"]))
        self.assertTrue(all("not proof" in x["qualification"]
                            for x in result["evidence"]))
        self.assertFalse(any("buyer" in x["summary"].lower()
                             for x in result["evidence"]))

    def test_product_page_excerpts_survive_research_to_writer(self):
        import crm_contact_research_service as CRS
        product_page=(
            "Fictional Pipes Ltd supplies HDPE pipes and fittings for "
            "infrastructure projects. Our PVC tubing range is produced "
            "on modern extrusion lines. Technical certificates are "
            "available on a case by case basis."
        )
        pages=[
            {"url":"https://fictionalpipes.example/products","text":product_page},
            {"url":"https://other-company.example/films","text":
               "HDPE film product, do not confuse customer identity"},
        ]
        extracted=CRS._application_page_excerpts({"pages":pages},"fictionalpipes.example")
        self.assertEqual(len(extracted),1)
        self.assertIn("HDPE pipes",extracted[0]["excerpt"])
        self.assertFalse(extracted[0]["buyer_purchase_proven"])
        original=self.db.execute("""SELECT result_json FROM crm_intake_research_jobs
            WHERE customer_id='CUS-FICTION'""").fetchone()["result_json"]
        source=json.loads(original)
        source["official_findings"][0]["application_page_excerpts"]=extracted
        self.db.execute("""UPDATE crm_intake_research_jobs SET result_json=?
            WHERE customer_id='CUS-FICTION'""",(json.dumps(source),))
        self.db.commit()
        enriched=B.from_research(self.db,"CUS-FICTION","fictionalpipes.example")
        self.assertIn("pipes",enriched["application_terms"])
        self.assertIn("HDPE",enriched["application_terms"])
        self.assertTrue(any("HDPE pipes" in item["summary"]
                            for item in enriched["evidence"]))
        self.assertFalse(any("other-company" in item["url"]
                            for item in enriched["evidence"]))

    def test_polyolefin_options_prefer_complementary_antioxidants(self):
        options=[
            {"code":"AO-1010","application_terms":["polyethylene","HDPE"]},
            {"code":"AO-1076","application_terms":["polyethylene","HDPE"]},
            {"code":"AO-168","application_terms":["polyethylene"]},
            {"code":"HALS-770","application_terms":["polyethylene"]}]
        picked=B.select_intro_offer_options(options,["polyethylene","PVC"])
        self.assertEqual([x["code"] for x in picked],["AO-1010","AO-168"])
        self.assertEqual(B.select_intro_offer_options(options,["rubber"]),[])
        no_created=B.select_intro_offer_options(options[:2],["HDPE"])
        self.assertEqual([x["code"] for x in no_created],["AO-1010","AO-1076"])
        self.assertEqual(options[1]["code"],"AO-1076")

    def test_transparent_pp_same_page_supports_tentative_3988(self):
        source={"official_findings":[{
            "site":"https://fictionalpipes.example/",
            "application_page_excerpts":[{
                "source_url":"https://fictionalpipes.example/clear-products",
                "excerpt":("We make transparent polypropylene containers "
                           "for household applications using our own injection lines.")}],
            "product_matches":[{
                "product_code":"3988","match_type":"medium",
                "evidence":[{"source_url":"https://fictionalpipes.example/clear-products",
                             "match_type":"medium","matched_terms":["polypropylene"]}]}]}]}
        self.db.execute("UPDATE crm_intake_research_jobs SET result_json=? "
                        "WHERE customer_id='CUS-FICTION'",(json.dumps(source),))
        good=B.from_research(self.db,"CUS-FICTION","fictionalpipes.example")
        self.assertEqual([x["code"] for x in good["application_fit_products"]],["3988"])
        self.assertIn("transparent polypropylene",good["application_terms"])
        self.assertEqual([x["code"] for x in B.select_intro_offer_options(
            good["application_fit_products"],good["application_terms"])],["3988"])
        # The transparency clue must be on the SAME official URL, never joined
        # from an unrelated page to a generic polypropylene product match.
        source["official_findings"][0]["product_matches"][0]["evidence"][0][
            "source_url"]="https://fictionalpipes.example/opaque-products"
        self.db.execute("UPDATE crm_intake_research_jobs SET result_json=? "
                        "WHERE customer_id='CUS-FICTION'",(json.dumps(source),))
        bad=B.from_research(self.db,"CUS-FICTION","fictionalpipes.example")
        self.assertEqual(bad["application_fit_products"],[])

    def test_untrusted_host_and_no_evidence_are_not_usable(self):
        self.assertEqual(B.from_research(self.db,"CUS-FICTION","another.example")
                         ["source_quality"],"insufficient")
        self.assertEqual(B.from_research(self.db,"CUS-MISSING","fictionalpipes.example")
                         ["application_terms"],[])

    def test_weak_industry_hint_never_becomes_grade_or_application_evidence(self):
        source={"official_findings":[{"site":"https://fictionalpipes.example/",
            "product_matches":[{"product_code":code,"match_type":"weak",
                "evidence":[{"source_url":"https://fictionalpipes.example/products",
                    "match_type":"weak","matched_terms":["plastics"]}]}
                for code in ("3988","6PPD","AO-1010","AO-168")]}]}
        self.db.execute("UPDATE crm_intake_research_jobs SET result_json=? "
                        "WHERE customer_id='CUS-FICTION'",(json.dumps(source),))
        result=B.from_research(self.db,"CUS-FICTION","fictionalpipes.example")
        self.assertEqual(result["application_fit_products"],[])
        self.assertEqual(result["application_terms"],[])
        self.assertEqual(result["source_quality"],"insufficient")

    def test_specialized_grade_needs_relevant_application_not_generic_sector(self):
        offers=[{"code":"3988","application_terms":["polypropylene"]},
                {"code":"6PPD","application_terms":["plastics"]}]
        self.assertEqual(B.select_intro_offer_options(offers,["polypropylene","plastics"]),[])
        real=[{"code":"6PPD","application_terms":["tire rubber"]}]
        self.assertEqual([x["code"] for x in
            B.select_intro_offer_options(real,["tire rubber"])],["6PPD"])
        self.assertTrue(B._grade_supported_for_terms("3988",
                                                     ["transparent polypropylene"]))
        self.assertFalse(B._grade_supported_for_terms("3988",
                                                      ["polypropylene"]))

    def test_old_ai_draft_with_wrong_grade_is_blocked_on_approval_and_send(self):
        import email_outbox_service as EOS
        def check(terms,code,candidates=None):
            # Include the specialized grade in this isolated test catalog.
            # Production has its own active discovery_products row.
            self.db.execute("""INSERT OR IGNORE INTO discovery_products(
                product_code,category,application_keywords_json,is_active)
                VALUES('6PPD','Rubber Antidegradant','["tire rubber"]',1)""")
            import json
            row={"customer_id":"CUS-FICTION","ai_provider":"codex","ai_metadata_json":json.dumps({
                "trial_inquiry_only":True,
                "grounded_copy_evidence":{
                    "official_application_terms":terms,
                    "seller_offer_candidates":candidates or [code]}}),
                "subject":"Supply of "+code+" | Synthetic Additives",
                "body_text":"We could offer "+code+" for technical review."}
            with patch.object(EOS.LBC,'PUBLIC_BRAND','lanjing'):
                return EOS.mandatory_ai_source_errors(row,self.db)
        self.assertTrue(check(["plastics"],"3988"))
        self.assertTrue(check(["polypropylene"],"3988"))
        self.assertEqual(check(["plastics"],"6PPD"),[])
        self.assertEqual(check(["polyethylene"],"AO-1010"),[])
        source=json.loads(self.db.execute(
            "SELECT result_json FROM crm_intake_research_jobs WHERE customer_id='CUS-FICTION'"
        ).fetchone()[0])
        source["official_findings"][0]["application_page_excerpts"].append({
            "source_url":"https://fictionalpipes.example/retreading",
            "excerpt":"Rubber tire retreading compounds are supplied for "
                      "ozone-resistant tread and cushion applications."})
        source["official_findings"][0]["product_matches"].append({
            "product_code":"6PPD","match_type":"medium",
            "evidence":[{"source_url":"https://fictionalpipes.example/retreading",
                         "matched_terms":["tire rubber"]}]})
        self.db.execute("UPDATE crm_intake_research_jobs SET result_json=? "
                        "WHERE customer_id='CUS-FICTION'",(json.dumps(source),))
        self.assertEqual(check(["tire rubber"],"6PPD"),[])
        self.assertEqual(check(["polyethylene"],"AO-1010",["AO-168"]),[])

        legacy={"customer_id":"CUS-FICTION","ai_provider":"codex",
                "ai_metadata_json":json.dumps({"trial_inquiry_only":True}),
                "subject":"Antioxidant supply for polyethylene",
                "body_text":"We offer AO-1010 and AO-168 for technical evaluation."}
        with patch.object(EOS.LBC,"PUBLIC_BRAND","lanjing"):
            self.assertEqual(EOS.mandatory_ai_source_errors(legacy,self.db),[])
            legacy["body_text"]="We offer nucleating agent 3988."
            self.assertTrue(EOS.mandatory_ai_source_errors(legacy,self.db))

    def test_official_distributor_grade_catalogue_does_not_need_end_use_keywords(self):
        """First-party grade sale != confirmed PP/PE end use or purchase."""
        import email_outbox_service as EOS
        product_page="https://fictionalpipes.example/chemicals/antioxidants"
        official={
            "official_findings":[{
                "site":"https://fictionalpipes.example/",
                "product_matches":[{
                    "product_code":code,
                    "match_type":"strong",
                    "evidence":[{
                        "source_url":product_page,
                        "match_type":"strong",
                        "matched_terms":[name],
                    }],
                } for code,name in (
                    ("AO-1010","RIANOX 1010"),
                    ("AO-1076","RIANOX 1076"),
                    ("AO-168","RIANOX 168"),
                )],
            }],
        }
        self.db.execute(
            "UPDATE crm_intake_research_jobs SET result_json=? "
            "WHERE customer_id='CUS-FICTION'",
            (json.dumps(official),),
        )
        self.db.commit()
        evidence=B.from_research(
            self.db,"CUS-FICTION","fictionalpipes.example")
        self.assertEqual(
            {p["code"] for p in evidence["application_fit_products"]},
            {"AO-1010","AO-1076","AO-168"})
        self.assertFalse(any(
            term.lower() in ("polyethylene","polypropylene","masterbatch")
            for term in evidence["application_terms"]))
        row={
            "customer_id":"CUS-FICTION",
            "ai_provider":"codex",
            "ai_metadata_json":json.dumps({
                "trial_inquiry_only":True,
                "grounded_copy_evidence":{
                    # Prior generation had only legacy evidence; authority
                    # is revalidated from the first-party research today.
                    "official_application_terms":[],
                },
            }),
            "subject":"Supplier cooperation for AO-1010, AO-1076 & AO-168",
            "body_text":(
                "Your official catalogue lists RIANOX 1010, 1076 and 168. "
                "We offer corresponding antioxidant categories as another "
                "potential sourcing option, without suggesting that you "
                "currently purchase from us."),
        }
        with patch.object(EOS.LBC,"PUBLIC_BRAND","lanjing"):
            self.assertEqual(
                EOS.mandatory_ai_source_errors(row,self.db),[])
            # An unsupported grade must still be rejected even if the model
            # puts it into a source-independent sales subject.
            row["subject"]="Antioxidant supply AO-626"
            errors=EOS.mandatory_ai_source_errors(row,self.db)
            self.assertTrue(errors)
            self.assertTrue(any("AO-626" in e for e in errors))
            # A code appearing on a DIFFERENT host doesn't establish buyer
            # usage; it still exists on Lanjing's sellable product list.
            official["official_findings"][0]["product_matches"][0][
                "evidence"][0]["source_url"]="https://unrelated.example/riantioxidants"
            self.db.execute(
                "UPDATE crm_intake_research_jobs SET result_json=? "
                "WHERE customer_id='CUS-FICTION'",
                (json.dumps(official),),
            )
            self.db.commit()
            row["subject"]="Supplier AO-1010"
            errors=EOS.mandatory_ai_source_errors(row,self.db)
            self.assertEqual(errors,[])
            row["body_text"]="Your company currently purchases AO-1010."
            self.assertEqual(EOS.mandatory_ai_source_errors(row,self.db),[])

    def test_application_grounding_and_primary_cta(self):
        self.assertEqual(B.quality_errors(
            "Antioxidant supply for PE pipe compounds",
            "Dear Team, I noticed your polyethylene products. "
            "We can supply AO-1010 or AO-168 for evaluation. "
            "Could you please forward this to the raw-material purchasing team?",
            terms=["polyethylene","PVC"],gateway=True),[])
        bad=B.quality_errors(
            "Polymer additive supply | Qingdao Lanjing Chemical",
            "Dear Team, we supply antioxidants, UV absorbers, HALS, "
            "flame retardants. Can we work together? Could you quote us?",
            terms=["polyethylene","PVC"],gateway=True)
        self.assertNotIn("missing_official_application_personalization",bad)
        self.assertNotIn("gateway_missing_explicit_procurement_referral",bad)
        self.assertNotIn("first_touch_requires_one_clear_question",bad)


class FirstTouchProviderQualityGateTests(unittest.TestCase):
    def test_independent_angle_not_blocked_by_old_crm_terms_and_grade_guards_remain(self):
        class EmptyContactCursor(list):
            def fetchall(self):
                return list(self)

        class DB:
            def execute(self,*a,**kw):
                if a and "SELECT * FROM contacts WHERE customer_id=" in a[0]:
                    return EmptyContactCursor()
                return None
        customer={"id":"CUS-SYNTHETIC","name":"Synthetic Poly Pipes Ltd",
                  "country":"Fictional","domain":"fictionalpipes.example",
                  "status":"待开发","excluded":0}
        contact={"role_class":"采购","email":"buyer@fictionalpipes.example"}
        warm={
            "full_historical_relationship":{
                "explicit_customer_referral":{"known":False}},
            "evidence":[{"type":"official_website_research",
                "source":"official first-party CRM research",
                "url":"https://fictionalpipes.example/products",
                "summary":"Official website application/product terms: polyethylene, PVC"}],
            "official_application_terms":["polyethylene","PVC"],
            "official_evidence_quality":"application_evidence",
            "application_fit_products":[
                {"code":"AO-1010","basis":"application_fit_not_customer_purchase",
                 "match_type":"medium","application_terms":["polyethylene"],
                 "source_url":"https://fictionalpipes.example/products"},
                {"code":"AO-168","basis":"application_fit_not_customer_purchase",
                 "match_type":"medium","application_terms":["polyethylene"],
                 "source_url":"https://fictionalpipes.example/products"}],
        }
        captured=[]
        def provider(ctx):
            captured.append(ctx)
            return {"suggested_subject":"Antioxidant supply for polyethylene piping",
                "suggested_body":("Dear Team,\n\nI noticed that your company "
                "works with polyethylene piping products. I'm Alex from Qingdao "
                "Lanjing Chemical in China. We can offer AO-1010 and AO-168 as "
                "possible stabilization additives, subject to your formulation "
                "and regulatory checks. Could you please forward this message "
                "to your raw-material purchasing or compounding colleague?"),
                "confidence":0.92,"risk_flags":[],"focus_products":["AO-1010","AO-168"]}
        catalog={"product_policy":{"sellable_product_catalog":[
                    {"code":"AO-1010","category":"抗氧剂"},
                    {"code":"AO-168","category":"抗氧剂"},
                    {"code":"HALS-770","category":"受阻胺光稳定剂"}]}}
        with patch.object(OUT.AIP,"provider_status",
                          return_value={"callable":True,"mode":"codex"}),\
             patch.object(OUT.AIP,"generate_initial_outreach",side_effect=provider),\
             patch.object(OUT.AIP,"current_model",return_value="synthetic"),\
             patch.object(OUT.LBC,"provider_context",return_value=catalog),\
             patch.object(OUT.LBC,"validate_customer_facing_text",return_value=[]),\
             patch("multi_sales_email_policy.ai_sender_context",return_value=None),\
             patch("provider_efficiency_guard.can_attempt",return_value=True),\
             patch("provider_efficiency_guard.mark"),\
             patch("first_touch_grade_confidence.evaluate",return_value=[
                 {"code":"AO-1010","allowed":True,"confidence":0.87,
                  "family":"antioxidant"},
                 {"code":"AO-168","allowed":True,"confidence":0.87,
                  "family":"antioxidant"}]),\
             patch.object(OUT.FIRST,"copy_errors",return_value=[]):
            good=OUT._ai_first_touch_copy(DB(),customer,contact,
                   warm_context=warm,trial_inquiry_mode=True)
            self.assertEqual(good[2],"ai_provider",good)
            self.assertEqual([p["code"] for p in captured[0]["allowed_products"]],
                             ["AO-1010","AO-168"])
            self.assertEqual(captured[0]["official_application_terms"],
                             ["polyethylene","PVC"])
            self.assertFalse(captured[0]["strategy"]["intro_product_categories_only"],
                             "official-backed seller offer options must not be suppressed as category-only")
            with patch.object(OUT.AIP,"generate_initial_outreach",return_value={
                "suggested_subject":"Stabilizer supply for cable compounds",
                "suggested_body":("Dear Team, I'm Alex from Qingdao Lanjing Chemical "
                "in China. Your current website describes cable compounds. "
                "We offer antioxidant families for consideration in processing "
                "stabilization. Could you connect me with procurement?"),
                "confidence":0.99,"risk_flags":[],"focus_products":[],
                "research":{"status":"completed","strategy":"current cable product line",
                    "sources":[{"url":"https://fictionalpipes.example/cables",
                        "title":"Cables","excerpt":"Cable compounds",
                        "finding":"Current application differs from old CRM terms"}],
                    "conflicts":["Old CRM mentions PVC pipes"],"limitations":[]}}):
                details={}
                revised=OUT._ai_first_touch_copy(DB(),customer,contact,
                       warm_context=warm,trial_inquiry_mode=True,rejection_info=details)
                self.assertEqual(revised[2],"ai_provider",revised)
                self.assertIn("cables",details["provider_research"]["sources"][0]["url"])
            # A Provider self-score of 0.49 is NOT a license to invent,
            # but it must not stop a fact-safe family-level introduction.
            with patch.object(OUT.AIP,"generate_initial_outreach",return_value={
                "suggested_subject":"Antioxidant options for plastic piping",
                "suggested_body":(
                    "Dear Team, I am with Qingdao Lanjing Chemical. "
                    "We supply polymer antioxidant families relevant to "
                    "polyethylene pipe processing. Could you forward this "
                    "email to the appropriate purchasing colleague?"),
                "confidence":0.49,"risk_flags":[],"focus_products":[]}):
                notes={}
                low=OUT._ai_first_touch_copy(DB(),customer,contact,
                    warm_context=warm,trial_inquiry_mode=True,
                    rejection_info=notes)
                self.assertEqual(low[2],"ai_provider",low)
                self.assertEqual(notes["provider_low_self_confidence_advisory"],0.49)
                self.assertEqual(notes["commercial_writing_review"]["advisories"],[])
                self.assertEqual(notes["commercial_writing_review"]["recipient_role"],
                                 "purchasing_contact")
            # A verified same-company named person is not automatically a
            # procurement manager. A truthful direct introduction without
            # "please forward to procurement" is now ACCEPTABLE; that phrase
            # is an optional strategy, never an independent hard veto.
            with patch.object(OUT.AIP,"generate_initial_outreach",
                              side_effect=lambda ctx: captured.append(ctx) or {
                "suggested_subject":"Polymer antioxidant supply introduction",
                "suggested_body":(
                    "Hello Synthetic Person, I am Alex from Qingdao Lanjing "
                    "Chemical. We supply antioxidant families for polymer "
                    "processing and would welcome a discussion if these "
                    "products may be relevant to your company's range. "
                    "Would a brief product catalogue be useful?"),
                "confidence":0.94,"risk_flags":[],"focus_products":[]}):
                named_contact={"name":"Synthetic Person",
                    "role_class":"销售","role":"Business Development",
                    "email":"synthetic.person@fictionalpipes.example",
                    "source":"External Agent API:third_party",
                    "verify_result":"通过","email_mx":1,"is_do_not_send":0}
                direct=OUT._ai_first_touch_copy(
                    DB(),customer,named_contact,
                    warm_context=warm,trial_inquiry_mode=True)
                self.assertEqual(direct[2],"ai_provider",direct)
                self.assertEqual(
                    captured[-1]["strategy"]["first_contact_mode"],
                    "named_business_contact_unconfirmed_buyer_role")
            # The later owner rule prohibits proactive sales inboxes.
            # Check that rule independently, then exercise the original
            # product/family assertions on an eligible generic gateway.
            prohibited={"role_class":"销售","role":"EXPORT",
                        "email":"sales@fictionalpipes.example"}
            with patch.object(OUT.AIP,"generate_initial_outreach",side_effect=provider) as blocked_provider, \
                 patch("sales_recipient_policy.log_pre_provider"):
                blocked=OUT._ai_first_touch_copy(DB(),customer,prohibited,
                    warm_context=warm,trial_inquiry_mode=True)
                self.assertNotEqual(blocked[2],"ai_provider",blocked)
                blocked_provider.assert_not_called()
            sales={"role_class":"其他","role":"General company inbox",
                   "email":"info@fictionalpipes.example"}
            with patch.object(OUT.AIP,"generate_initial_outreach",
                              side_effect=provider):
                tentative=OUT._ai_first_touch_copy(DB(),customer,sales,
                    warm_context=warm,trial_inquiry_mode=True)
                self.assertEqual(tentative[2],"ai_provider",tentative)
                self.assertEqual([x["code"] for x in captured[-1]["allowed_products"]],
                                 ["AO-1010","AO-168"])
                self.assertFalse(captured[-1]["recipient_grade_role_verified"])
            with patch.object(OUT.AIP,"generate_initial_outreach",return_value={
                "suggested_subject":"Antioxidants for polyethylene pipes",
                "suggested_body":("Hello, we supply polymer antioxidant families "
                    "for consideration in polyethylene pipe and fitting "
                    "manufacturing where processing stability matters. "
                    "Could you please forward this introduction to your "
                    "raw-material purchasing or technical colleague?"),
                "confidence":0.99,"risk_flags":[],"focus_products":[]}):
                family=OUT._ai_first_touch_copy(DB(),customer,sales,
                    warm_context=warm,trial_inquiry_mode=True)
                self.assertEqual(family[2],"ai_provider",family)
            # The exact EML-0412 failure pattern: a Chinese category in
            # focus_products is NOT an unapproved technical grade.
            with patch.object(OUT.AIP,"generate_initial_outreach",return_value={
                "suggested_subject":"Antioxidant supply — purchasing contact",
                "suggested_body":(
                    "Dear Sales Team, our website research suggests your "
                    "polyethylene pipes may benefit from speaking with an "
                    "antioxidant supplier. Could you please forward this email "
                    "to raw-material purchasing? Alternatively, share the "
                    "appropriate business email address."),
                "confidence":0.90,"risk_flags":[],"focus_products":["抗氧剂"]}):
                family_focus=OUT._ai_first_touch_copy(
                    DB(),customer,sales,warm_context=warm,trial_inquiry_mode=True)
                self.assertEqual(family_focus[2],"ai_provider",family_focus)
            # A catalogue-backed grade in focus_products is allowed even for
            # a referral gateway; the role must not erase an actual offer.
            with patch.object(OUT.AIP,"generate_initial_outreach",return_value={
                "suggested_subject":"Antioxidant supplier — purchasing",
                "suggested_body":(
                    "We offer antioxidants for relevant polyethylene pipes. "
                    "Could you please forward this email to purchasing?"),
                "confidence":0.9,"risk_flags":[],"focus_products":["AO-1010"]}):
                still_blocked=OUT._ai_first_touch_copy(
                    DB(),customer,sales,warm_context=warm,trial_inquiry_mode=True)
                self.assertEqual(still_blocked[2],"ai_provider")


            # "focus_products=[]" is NOT a bypass: hidden UV-P in a
            # category-only BODY must be rejected before it enters CRM.
            with patch.object(OUT.AIP,"generate_initial_outreach",return_value={
                "suggested_subject":"UV-P supply for polyethylene piping",
                "suggested_body":("Hello, we could supply UV-P as an exact "
                    "grade for polyethylene pipes, subject to your needs. "
                    "Could you please connect us with raw-material purchasing "
                    "or the responsible technical colleague for evaluation?"),
                "confidence":0.99,"risk_flags":[],"focus_products":[]}):
                hidden=OUT._ai_first_touch_copy(DB(),customer,sales,
                    warm_context=warm,trial_inquiry_mode=True)
                self.assertEqual(hidden[2],"provider_copy_rejected",hidden)

class HttpProviderContractTests(unittest.TestCase):
    def test_http_first_touch_receives_application_quality_guidance(self):
        import email_ai_provider as AIP
        import provider_context_monitor as CONTEXT

        class FakeResponse:
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def read(self):return b'{"analysis":{"suggested_body":"synthetic"}}'
        sent=[]
        def fake_http(request):
            sent.append(json.loads(request.data.decode("utf-8")))
            return FakeResponse()
        with patch.object(AIP,"MODE","http"),\
             patch.object(AIP,"active_profile",return_value=None),\
             patch.object(AIP,"HTTP_URL","http://127.0.0.1:18181/mock"),\
             patch.object(AIP,"HTTP_TOKEN",""),\
             patch.object(AIP,"require_provider_enabled"),\
             patch.object(AIP,"_require_customer_copy_policy"),\
             patch.object(AIP.PUP,"require_task"),\
             patch.object(AIP,"skill_route",return_value={"skill_display":[]}),\
             patch.object(AIP,"_load_routed_skills",return_value=("",[])),\
             patch.object(AIP,"_provider_audit_meta",return_value={}),\
             patch.object(AIP,"_finish_provider_audit",side_effect=lambda d,*a,**kw:d),\
             patch.object(AIP,"current_model",return_value="fake-test-model"),\
             patch.object(CONTEXT,"measure",return_value={}),\
             patch.object(AIP.urllib.request,"urlopen",side_effect=fake_http):
            AIP._http_request("generate_initial_outreach_v1",
                AIP.INITIAL_OUTREACH_PROMPT_VERSION,{
                    "official_application_terms":["polyethylene","pipes"],
                    "strategy":{"gateway_mode":True},
                    "application_fit_options":[
                        {"code":"AO-1010",
                         "basis":"seller_offer_option_for_official_application_not_purchase"}]})
        self.assertEqual(len(sent),1)
        self.assertIn("verified primary sources",sent[0]["first_touch_quality_rules"])
        self.assertIn("no product or question quota",sent[0]["first_touch_quality_rules"])
        self.assertIn("not",sent[0]["first_touch_quality_rules"].lower())
        self.assertEqual(sent[0]["context"]["official_application_terms"],
                         ["polyethylene","pipes"])
