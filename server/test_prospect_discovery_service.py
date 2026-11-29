import os
import tempfile
import unittest

import db
import prospect_discovery_service as PDS


class ProspectDiscoveryServiceTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="prospect-service-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_search_queries_are_product_country_based_bounded_and_deduped(self):
        rows = PDS.generate_search_queries(self.conn, ["AO-1010", "AO-168"], "India")
        self.assertTrue(rows)
        self.assertLessEqual(len(rows), 20)
        self.assertEqual(len(rows), len({x["query"].lower() for x in rows}))
        self.assertTrue(all(x["country"] == "India" for x in rows))
        self.assertTrue(any('antioxidant 1010 distributor supplier company India' == x["query"] for x in rows))
        self.assertTrue(any("polymer additives distributor company India" in x["query"] for x in rows))
        self.assertTrue(any("company manufacturer supplier India" in x["query"] for x in rows))
        self.assertEqual({x["product_code"] for x in rows}, {"AO-1010", "AO-168"})
        brazil = PDS.generate_search_queries(self.conn, ["AO-1010"], "Brazil")
        self.assertTrue(brazil)
        self.assertTrue(all(x["country"] == "Brazil" for x in brazil))

    def test_common_product_sets_add_buyer_use_case_strategy_without_changing_score(self):
        ao = PDS.generate_search_queries(
            self.conn, ["AO-1010", "AO-1076", "AO-168"], "India", limit=20
        )
        self.assertTrue(any(
            r.get("strategy_scope") and "antioxidant polymer additives distributor" in r["query"]
            for r in ao
        ))
        cable = PDS.generate_search_queries(
            self.conn, ["AO-1010", "AO-168", "HALS-770", "HALS-944"], "United States", limit=20
        )
        self.assertTrue(any("cable compound polymer additives manufacturer" in r["query"] for r in cable))
        fr = PDS.generate_search_queries(
            self.conn, ["BDP", "DBDPE", "BDDP", "FR-245", "BPS"], "India", limit=20
        )
        self.assertTrue(any("engineering plastics" in r["query"] for r in fr))
        self.assertTrue(any("cable compound" in r["query"] for r in fr))
        single = PDS.generate_search_queries(self.conn, ["DBDPE"], "India", limit=20)
        self.assertTrue(any(
            r.get("query_type") == "buyer_strategy" and "flame retardant" in r["query"]
            for r in single
        ))

        # Query strategy is retrieval-only: deterministic candidate scoring stays unchanged.
        before = PDS.simple_score(
            exact=True, category=True, distributor=True, has_contact=True
        )
        PDS.generate_search_queries(self.conn, ["AO-1010", "AO-1076", "AO-168"], "Brazil")
        after = PDS.simple_score(
            exact=True, category=True, distributor=True, has_contact=True
        )
        self.assertEqual(before, after)

    def test_multi_product_query_budget_is_fair_shared(self):
        codes = ["AO-1010", "AO-1076", "AO-1330", "AO-168", "AO-626"]
        rows = PDS.generate_search_queries(self.conn, codes, "South Korea", limit=20)
        self.assertEqual(len(rows), 20)
        counts = {code: 0 for code in codes}
        for row in rows:
            counts[row["product_code"]] += 1
        self.assertTrue(all(counts[code] >= 2 for code in codes), counts)
        self.assertEqual(set(counts), set(codes))
        self.assertTrue(any("산화방지제" in r["query"] for r in rows))
        self.assertTrue(any("마스터배치" in r["query"] for r in rows))
        self.assertTrue(any(r.get("localized") for r in rows))
        for code in codes:
            self.assertTrue(any(
                r["product_code"] == code and r["query_type"] == "exact"
                for r in rows
            ), (code, rows))

    def test_cross_category_korea_queries_are_or_and_category_balanced(self):
        codes = ["AO-168", "BDP", "BDDP"]
        rows = PDS.generate_search_queries(self.conn, codes, "South Korea", limit=20)
        self.assertTrue(rows)
        self.assertTrue(any("산화방지제" in r["query"] for r in rows), rows)
        self.assertTrue(any("난연제" in r["query"] for r in rows), rows)
        for code in codes:
            self.assertTrue(any(
                r["product_code"] == code and r["query_type"] == "exact"
                for r in rows
            ), (code, rows))
        self.assertTrue(any(r.get("category") == "Antioxidant" for r in rows if r.get("localized")))
        self.assertTrue(any(r.get("category") == "Flame Retardant" for r in rows if r.get("localized")))

    def test_business_mvp_product_and_country_coverage(self):
        rows = self.conn.execute(
            "SELECT product_code,category FROM discovery_products WHERE is_active=1"
        ).fetchall()
        self.assertGreaterEqual(len(rows), 20)
        self.assertEqual(
            {r["category"] for r in rows},
            {"Antioxidant", "UV Absorber", "HALS", "Flame Retardant"},
        )
        required = {
            "AO-1010","AO-1076","AO-168","AO-1330","AO-626",
            "UV-531","UV-328","UV-329","UV-P","UV-234",
            "HALS-770","HALS-944","HALS-622","HALS-123",
            "DBDPE","BDP","ADP","BDDP","FR-245","BPS",
        }
        self.assertTrue(required.issubset({r["product_code"] for r in rows}))
        self.assertGreaterEqual(len(PDS.MVP_ACTIVE_COUNTRIES), 30)
        self.assertGreaterEqual(len(PDS.COUNTRY_REGIONS), 9)
        self.assertTrue({"Italy","Germany","United States","Canada","Japan","Taiwan"}.issubset(set(PDS.MVP_ACTIVE_COUNTRIES)))
        self.assertTrue(PDS.HARD_EXCLUDED_COUNTRIES.isdisjoint(set(PDS.MVP_ACTIVE_COUNTRIES)))
        for country in PDS.MVP_ACTIVE_COUNTRIES:
            self.assertTrue(PDS.generate_search_queries(self.conn, ["AO-1010"], country))

    def test_normalize_and_dedup_against_prospect_and_crm(self):
        ident = PDS.normalize_candidate_identity("ABC Chemicals Pvt. Ltd.", "https://www.abc.com/products")
        self.assertEqual(ident["normalized_name"], "abc chemicals")
        self.assertEqual(ident["domain"], "abc.com")

        now = db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates
               (id,company_name,normalized_name,website,domain,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?)""",
            ("PRO-0100", "ABC Chemicals", "abc chemicals", "https://abc.com", "abc.com", now, now),
        )
        d = PDS.dedup_candidate(self.conn, company_name="ABC Chemicals Limited", website="http://www.abc.com")
        self.assertEqual(d["status"], "possible_duplicate")
        self.assertEqual(d["prospect_id"], "PRO-0100")

        self.conn.execute(
            """INSERT INTO customers(id,name,norm_name,domain,created_at,updated_at)
               VALUES(?,?,?,?,?,?)""",
            ("CUS-0999", "Existing Polymer LLC", "existing polymer", "existing.com", now, now),
        )
        d2 = PDS.dedup_candidate(
            self.conn, company_name="Existing Polymer LLC", website="https://existing.com/about"
        )
        self.assertEqual(d2["status"], "existing_crm_customer")
        self.assertEqual(d2["crm_customer_id"], "CUS-0999")

    def test_name_only_cross_domain_dedup_cannot_merge_unrelated_sites(self):
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates
               (id,company_name,normalized_name,website,domain,created_at,updated_at)
               VALUES('PRO-WRONG','About Us','about us',
                      'https://company-a.example/','company-a.example',?,?)""",
            (now,now),
        )
        self.assertEqual(PDS.dedup_candidate(
            self.conn,company_name="About Us",
            website="https://company-b.example/about")["status"],"new")
        self.assertEqual(PDS.dedup_candidate(
            self.conn,company_name="About Us",
            website="https://company-a.example/products")["status"],"possible_duplicate")
        self.assertEqual(PDS.dedup_candidate(
            self.conn,company_name="Real Polymer Ltd",
            website="https://company-a.example")["status"],"possible_duplicate")
        self.conn.execute(
            """INSERT INTO customers(id,name,norm_name,domain,created_at,updated_at)
               VALUES('CUS-ALT','Other Chemical Ltd','other chemical',
                      'otherchemical.example',?,?)""",(now,now))
        self.assertEqual(PDS.dedup_candidate(
            self.conn,company_name="Other Chemical Ltd",
            website="https://different-official.example")["status"],"new")

    def test_main_home_navigation_title_is_not_company_identity(self):
        self.assertTrue(PDS.company_identity_quality("Main Home","synthetic-polymer.example")["suspicious"])
        self.assertFalse(PDS.company_identity_quality("Synthetic Polymer Ltd","synthetic-polymer.example")["suspicious"])

    def test_company_identity_quality_blocks_seo_titles_but_keeps_real_entities(self):
        bad1 = PDS.company_identity_quality(
            "UV Stabilizer Masterbatches Manufacturer and Supplier", "kanplas.com"
        )
        bad2 = PDS.company_identity_quality(
            "Polymer Compounds Manufacturers & exporters", "applindustries.com"
        )
        self.assertTrue(bad1["suspicious"])
        self.assertTrue(bad2["suspicious"])
        product_subdomain = PDS.company_identity_quality(
            "Flame Retardant", "flame-retardant.alfa-chemistry.com"
        )
        self.assertTrue(product_subdomain["suspicious"])
        self.assertTrue(product_subdomain["pure_generic_product_title"])
        listicle = PDS.company_identity_quality(
            "Top 7 Reputable Plastic Additives Companies in Vietnam", "en.vnapex.com"
        )
        self.assertTrue(listicle["suspicious"])
        self.assertTrue(listicle["listicle_title"])
        noisy_titles = [
            ("Matrix Plastics Leading UK specialists in colour compounds", "matrix-plastics.co.uk"),
            ("Lon Dah Industries Sdn Bhd Today", "londah.com"),
            ("A1 Polymers: Your", "a1polymers.co.uk"),
            ("Skip to main content Masterbatch Manufacturer & Suppliers | Colloids Ltd", "colloids.com"),
            ("Expertos en masterbatch para la industria del plástico", "colorbatch.com.mx"),
            ("Dhaka Yellow Pages", "dhakayellowpages.com"),
            ("Additive Masterbatches Trader - Wholesaler / Distributor", "bajajmasterbatches.com"),
            ("easyfairs-internal", "ulm.kpa-messe.de"),
            ("English CONTACT US Company Overview Titan Polymer", "titanpolymer.com.vn"),
            ("Great Performance CalizaBlend", "calizablend.com.vn"),
        ]
        for name, domain in noisy_titles:
            with self.subTest(name=name):
                self.assertTrue(PDS.company_identity_quality(name, domain)["suspicious"])
        # Real screenshot regressions: these are SEO headings/page navigation,
        # not the legal or trading names that the official sites publish.
        screenshot_titles = [
            ("Distribuzione Materie Plastiche in Italia", "arcoplexgroup.it"),
            ("Global Supplier Of Finished Products & Machined Components", "samaterials.co.uk"),
            ("Masterbatch Manufacturer in Netherlands", "perfectcolourants.com"),
            ("About Us", "bestcolorant.com"),
        ]
        for name, domain in screenshot_titles:
            with self.subTest(screenshot_title=name):
                quality=PDS.company_identity_quality(name,domain)
                self.assertTrue(quality["suspicious"],quality)
                self.assertTrue(quality["page_heading_noise"],quality)
        for legitimate,domain in [
            ("Arcoplex Group","arcoplexgroup.it"),
            ("Stanford Advanced Materials","samaterials.co.uk"),
            ("Perfect Colourants & Plastics Pvt.Ltd","perfectcolourants.com"),
            ("Best Plastics Technology Co., Ltd.","bestcolorant.com"),
        ]:
            with self.subTest(real_name=legitimate):
                self.assertFalse(PDS.company_identity_quality(legitimate,domain)["suspicious"])

        self.assertFalse(PDS.company_identity_quality(
            "Kanpur Plastipack Ltd.", "kanplas.com"
        )["suspicious"])
        self.assertFalse(PDS.company_identity_quality(
            "APPL Industries Ltd.", "applindustries.com"
        )["suspicious"])
        self.assertFalse(PDS.company_identity_quality(
            "Masterbatch Global", "masterbatchglobal.com"
        )["suspicious"])
        tagline=PDS.company_identity_quality(
            "The reputable Vietnamese distributor of plastic additives since 2008",
            "en.vutran.com.vn",
        )
        self.assertTrue(tagline["suspicious"],tagline)
        self.assertTrue(tagline["tagline_noise"],tagline)
        baban=PDS.company_identity_quality(
            "BabanPlastic Where Ordinary Polymers Become Extraordinary Materials At BabanPlastic",
            "babanplastic.com",
        )
        self.assertTrue(baban["suspicious"],baban)
        self.assertTrue(baban["tagline_noise"],baban)
        self.assertFalse(PDS.company_identity_quality("BabanPlastic","babanplastic.com")["suspicious"])


    def test_korean_trade_day_news_is_not_a_trading_company(self):
        self.assertEqual(
            PDS.classify_company_type(
                "제58회 무역의 날 코리아 소재 기술연구 고품질 제품생산 "
                "MA BDO THF PTMEG"),
            "manufacturer")
        self.assertEqual(
            PDS.classify_company_type(
                "원료 무역회사 무역업체 수출입 화학제품 공급"),
            "trader")
        self.assertIsNone(
            PDS.classify_company_type("제58회 무역의 날 행사 뉴스"))


    def test_company_type_match_negative_and_weak(self):
        self.assertEqual(PDS.classify_company_type("고분자 원료 유통 회사"), "distributor")
        self.assertEqual(PDS.classify_company_type("마스터배치 전문 업체"), "masterbatch")
        self.assertEqual(PDS.classify_company_type("플라스틱 컴파운드 생산"), "compounder")

        self.assertEqual(PDS.classify_company_type("Global polymer additives distributor"), "distributor")
        self.assertEqual(PDS.classify_company_type("Engineering plastic compound manufacturer"), "compounder")
        product = dict(self.conn.execute(
            "SELECT * FROM discovery_products WHERE product_code='AO-1010'"
        ).fetchone())
        strong = PDS.match_product(product, "We supply ANTIOXIDANT 1010 for polypropylene.")
        self.assertEqual((strong.match_type, strong.match_score), ("strong", 40))
        medium = PDS.match_product(product, "We distribute hindered phenolic antioxidant solutions.")
        self.assertEqual((medium.match_type, medium.match_score), ("medium", 25))
        negative = PDS.match_product(product, "Natural food antioxidant ingredients.")
        self.assertEqual(negative.match_type, "negative")
        weak = PDS.match_product(product, "We are a plastics company.")
        self.assertEqual(weak.match_type, "weak")

    def test_latin_keyword_matching_uses_token_boundaries(self):
        bdp = dict(self.conn.execute(
            "SELECT * FROM discovery_products WHERE product_code='BDP'"
        ).fetchone())
        false_hit = PDS.match_product(
            bdp,
            "Customer support and supported global chemical supply services.",
        )
        self.assertFalse(
            false_hit and false_hit.match_score == 15 and "PPO" in false_hit.matched_terms,
            false_hit,
        )
        true_hit = PDS.match_product(bdp, "PPO engineering plastics compounds.")
        self.assertIsNotNone(true_hit)
        self.assertEqual((true_hit.match_type, true_hit.match_score), ("medium", 15))
        self.assertIn("PPO", true_hit.matched_terms)

    def test_app_grade_requires_flame_retardant_context(self):
        app = {
            "product_code": "APP",
            "exact_keywords_json": '["APP flame retardant", "APP"]',
            "generic_keywords_json": '["polymer flame retardant", "flame retardant additive"]',
            "application_keywords_json": '["engineering plastics", "wire and cable", "polymer compounding", "masterbatch"]',
            "buyer_type_keywords_json": '["flame retardant distributor", "engineering plastics compounder", "cable compound manufacturer", "masterbatch manufacturer"]',
            "negative_keywords_json": '[]',
        }
        directory = PDS.match_product(
            app,
            "Add Listing Sign In. Download our app. Browse wholesale suppliers, Amazon FBA and apparel categories.",
        )
        self.assertFalse(
            directory and directory.match_type == "strong" and "APP" in directory.matched_terms,
            directory,
        )
        legitimate = PDS.match_product(
            app,
            "We source APP for intumescent flame retardant coatings and polymer masterbatch production.",
        )
        self.assertIsNotNone(legitimate)
        self.assertEqual((legitimate.match_type, legitimate.match_score), ("strong", 40))
        self.assertIn("APP", legitimate.matched_terms)

        industrial_but_not_app = PDS.match_product(
            app,
            "Polymer and plastics marketplace. Download our app to browse masterbatch "
            "and compound suppliers.",
        )
        self.assertFalse(
            industrial_but_not_app
            and industrial_but_not_app.match_type == "strong"
            and "APP" in industrial_but_not_app.matched_terms,
            industrial_but_not_app,
        )
        credit_app = PDS.match_product(
            app,
            "We supply bulk industrial chemicals to polymer processors. Credit App "
            "Request A Quote. Plastics and coatings customers are welcome.",
        )
        self.assertFalse(
            credit_app
            and credit_app.match_type == "strong"
            and "APP" in credit_app.matched_terms,
            credit_app,
        )

    def test_directory_and_marketplace_identity_is_not_a_company(self):
        for name, domain in (
            ("EN", "en.indotrading.com"),
            ("Indotrading", "indotrading.com"),
            ("Korea Business Directory", "koreabusinessdirectory.avalinks.app"),
            ("Dataforthai", "dataforthai.com"),
            ("wer liefert was (wlw) Deutschland", "wlw.de"),
        ):
            quality = PDS.company_identity_quality(name, domain)
            self.assertTrue(quality["suspicious"], (name, domain, quality))
            self.assertTrue(quality["platform_signal"], (name, domain, quality))
        legitimate = PDS.company_identity_quality(
            "Rock Chemicals Inc.", "rockchemicalsinc.com"
        )
        self.assertFalse(legitimate["suspicious"], legitimate)
        self.assertFalse(legitimate["platform_signal"], legitimate)

    def test_dbdpe_buyer_role_is_flame_retardant_specific(self):
        product = dict(self.conn.execute(
            "SELECT * FROM discovery_products WHERE product_code='DBDPE'"
        ).fetchone())
        general = PDS.match_product(
            product,
            "General chemical distributor serving industrial customers.",
        )
        self.assertFalse(
            general and general.match_type == "medium" and general.match_score == 20,
            general,
        )
        relevant = PDS.match_product(
            product,
            "We are a flame retardant supplier for polymer processors.",
        )
        self.assertIsNotNone(relevant)
        self.assertEqual((relevant.match_type, relevant.match_score), ("medium", 20))
        self.assertIn("flame retardant supplier", relevant.matched_terms)

    def test_simple_score_is_deterministic_and_weak_only_cannot_qualify(self):
        s = PDS.simple_score(exact=True, distributor=True, has_contact=True)
        self.assertEqual(s["total_score"], 70)
        self.assertEqual(s["status"], "qualified")
        s2 = PDS.simple_score(category=True, compounder=True, has_contact=True)
        self.assertEqual(s2["total_score"], 50)
        self.assertEqual(s2["status"], "discovered")
        weak = PDS.simple_score(exact=True, distributor=True, weak_only=True)
        self.assertEqual(weak["status"], "discovered")
        self.assertLess(weak["total_score"], 60)
        neg = PDS.simple_score(exact=True, negative=True)
        self.assertEqual((neg["total_score"], neg["status"]), (0, "rejected"))


    def test_buyer_fit_distinguishes_four_commercial_roles(self):
        exact = [{"match_type": "strong"}]
        self.assertEqual(
            PDS.classify_buyer_fit("Polymer additives distributor serving processors", "distributor", exact)["fit"],
            "distributor_buyer",
        )
        self.assertEqual(
            PDS.classify_buyer_fit("Engineering plastics and cable compound manufacturer", "manufacturer", exact)["fit"],
            "target_buyer",
        )
        self.assertEqual(
            PDS.classify_buyer_fit(
                "Manufacturer of premium masterbatches, compounds, additives and fillers. Additives manufacturer.",
                "masterbatch", exact,
            )["fit"],
            "mixed_peer_buyer",
        )
        self.assertEqual(
            PDS.classify_buyer_fit(
                "Antioxidant manufacturer and additives manufacturer. Our antioxidants include AO-1010.",
                "manufacturer", exact,
            )["fit"],
            "supplier_peer",
        )
        self.assertEqual(
            PDS.classify_buyer_fit(
                "Manufacturer & distributor of polymer additives. We serve cable industry and masterbatches.",
                "distributor", exact,
            )["fit"],
            "supplier_peer",
        )
        self.assertEqual(
            PDS.classify_buyer_fit(
                "Manufacturer of functional additives. Product usage: masterbatch and compounds.",
                "masterbatch", exact,
            )["fit"],
            "supplier_peer",
        )
        self.assertEqual(
            PDS.classify_buyer_fit(
                "World-class masterbatch and polymer compounds manufacturer. Additive Masterbatches include Antioxidant Masterbatch, UV Stabilizer Masterbatch and Flame Retardant Masterbatch.",
                "masterbatch", exact,
            )["fit"],
            "target_buyer",
        )
        self.assertEqual(
            PDS.classify_buyer_fit(
                "Supplier of additives for coatings, plastics and adhesives. Product groups include rheology additives.",
                "distributor", exact,
            )["fit"],
            "supplier_peer",
        )
        self.assertEqual(
            PDS.classify_buyer_fit("Industrial chemicals company", "manufacturer", exact)["fit"],
            "unknown",
        )

    def test_additive_supplier_customer_output_is_not_own_manufacturing(self):
        for text in (
            "We manufacture antioxidants for masterbatch manufacturers.",
            "We produce polymer additives for a major cable compound manufacturer.",
            "We manufacture antioxidants and supply to a compounder.",
        ):
            self.assertEqual(PDS.classify_buyer_fit(text,"manufacturer",[])["fit"],"supplier_peer",text)
        self.assertEqual(PDS.classify_buyer_fit(
            "We manufacture antioxidants. We also operate a plant. We manufacture premium masterbatches.",
            "manufacturer",[])["fit"],"mixed_peer_buyer")

    def test_buyer_fit_ignores_privacy_distributor_noise(self):
        exact = [{"match_type": "strong"}]
        text = "Global masterbatch manufacturers. Privacy: affiliates, contractors, dealers, distributors and retailers."
        self.assertEqual(PDS.classify_buyer_fit(text, "distributor", exact)["fit"], "target_buyer")

    def test_buyer_fit_detects_manufacturer_with_additive_portfolio_as_peer(self):
        exact = [{"match_type": "strong"}]
        text = "Specialty polymer and thermoplastic manufacturer. Products include Polymer Additives, Antioxidant Additives and Flame Retardant Additives."
        self.assertEqual(PDS.classify_buyer_fit(text, "masterbatch", exact)["fit"], "supplier_peer")

    def test_buyer_fit_detects_explicit_additive_supplier_language_as_peer(self):
        exact = [{"match_type": "strong"}]
        self.assertEqual(PDS.classify_buyer_fit(
            "Global supplier of polymer additives. We develop and manufacture performance additives for plastics.",
            "distributor", exact)["fit"], "supplier_peer")

    def test_review_priority_orders_buyers_above_supplier_peers(self):
        strong = [{"match_type": "strong", "match_score": 40}]
        target = PDS.compute_review_priority(
            buyer_fit="target_buyer", matches=strong, country_validation_status="confirmed",
            has_contact=True, total_score=70,
        )
        mixed = PDS.compute_review_priority(
            buyer_fit="mixed_peer_buyer", matches=strong, country_validation_status="likely",
            has_contact=True, total_score=50,
        )
        peer = PDS.compute_review_priority(
            buyer_fit="supplier_peer", matches=strong, country_validation_status="confirmed",
            has_contact=True, total_score=80,
        )
        self.assertEqual(target["tier"], "high")
        self.assertGreater(target["score"], mixed["score"])
        self.assertEqual((peer["score"], peer["tier"]), (0, "low"))

    def test_search_queries_are_company_oriented_and_retry_removes_ambiguous_wrapper(self):
        rows = PDS.generate_search_queries(self.conn, ["AO-1010"], "India")
        self.assertTrue(rows)
        self.assertTrue(all('"' not in x["query"] for x in rows))
        self.assertTrue(any("company India" in x["query"] for x in rows))
        retry = PDS.generate_retry_query(
            "hindered phenolic antioxidant polymer additives distributor company India",
            "generic_distributor", "India",
        )
        self.assertIn("chemical company products contact India", retry)
        self.assertNotIn('"', retry)

    def test_country_validation_confirmed_mismatch_and_unknown(self):
        confirmed = PDS.validate_candidate_country(
            "India", "example.in",
            {"combined_text": "Company in Vadodara India", "phones": ["+91 9876543210"]},
        )
        self.assertEqual(confirmed["status"], "confirmed")
        self.assertEqual(confirmed["country"], "India")

        mismatch = PDS.validate_candidate_country(
            "India", "example.com",
            {"combined_text": "Polymer additives company in China", "phones": ["+86 532 1234567"]},
        )
        self.assertEqual(mismatch["status"], "mismatch")
        self.assertEqual(mismatch["country"], "China")

        dutch_group = PDS.validate_candidate_country(
            "Netherlands", "wittenburggroup.com",
            {
                "combined_text": (
                    "Witcom Engineering Plastics is located at Etten-Leur, the Netherlands. "
                    "The group also owns Xunfeng in Zhuhai, China."
                ),
                "phones": ["0031-(0)76 504 3080", "+86(0)756-6338288"],
            },
        )
        self.assertEqual(dutch_group["status"], "confirmed")
        self.assertEqual(dutch_group["country"], "Netherlands")

        iran_mismatch = PDS.validate_candidate_country(
            "UAE", "behinpolymerco.com",
            {"combined_text": "تأمین کننده مواد اولیه صنایع در بازارهای داخلی و خارجی ایران", "phones": []},
        )
        self.assertEqual(iran_mismatch["status"], "mismatch")
        self.assertEqual(iran_mismatch["country"], "Iran")

        for country, domain, text, phone in (
            ("Saudi Arabia", "example.sa", "Company in Riyadh Saudi Arabia", "+966 11 1234567"),
            ("Vietnam", "example.vn", "Polymer company in Ho Chi Minh Vietnam", "+84 28 1234567"),
            ("South Korea", "example.kr", "Chemical company in Seoul South Korea", "+82 2 1234567"),
            ("Brazil", "example.br", "Masterbatch company in Sao Paulo Brazil", "+55 11 1234567"),
        ):
            result = PDS.validate_candidate_country(
                country, domain, {"combined_text": text, "phones": [phone]}
            )
            self.assertEqual(result["status"], "confirmed")
            self.assertEqual(result["country"], country)

        unknown = PDS.validate_candidate_country(
            "India", "example.com",
            {"combined_text": "Global polymer additives distributor", "phones": []},
        )
        self.assertEqual(unknown["status"], "unknown")
        self.assertIsNone(unknown["country"])

        us = PDS.validate_candidate_country(
            "United States", "example.us",
            {"combined_text": "Polymer additives company in Texas United States", "phones": ["+1 713 555 0100"]},
        )
        self.assertEqual(us["status"], "confirmed")
        self.assertEqual(us["country"], "United States")
        self.assertFalse(any(x.get("country") == "Canada" and x.get("kind") == "phone" for x in us["signals"]))

    def test_single_target_text_loses_to_strong_conflicting_company_location(self):
        global_exporter = PDS.validate_candidate_country(
            "Argentina", "perfectcolourants.com",
            {"combined_text": "India manufacturer exporting to Argentina and Mexico", "phones": ["+91 63588 70805"]},
        )
        self.assertEqual(global_exporter["status"], "mismatch")
        self.assertEqual(global_exporter["country"], "India")

        local_with_export_market = PDS.validate_candidate_country(
            "Argentina", "local.com.ar",
            {"combined_text": "Argentina distributor exporting to India", "phones": []},
        )
        self.assertEqual(local_with_export_market["status"], "confirmed")
        self.assertEqual(local_with_export_market["country"], "Argentina")

    def test_global_market_list_does_not_make_target_country_likely(self):
        result = PDS.validate_candidate_country(
            "Saudi Arabia", "samaterials.com",
            {"combined_text": "Global supplier serving Saudi Arabia India UAE Thailand Korea Malaysia Philippines", "phones": ["(949) 407-8904"]},
        )
        self.assertEqual(result["status"], "unknown")
        self.assertIsNone(result["country"])

    def test_portuguese_supplier_network_is_classified_as_distributor(self):
        text = (
            "Com uma ampla rede de relacionamento com fornecedores ao redor do mundo, "
            "somos especialistas no fornecimento de produtos químicos e polímeros."
        )
        self.assertEqual(PDS.classify_company_type(text), "distributor")
        self.assertIsNone(PDS.classify_company_type("Fabricamos aditivos e fornecemos qualidade aos clientes."))

    def test_argentina_rejects_philippines_company_signals(self):
        result = PDS.validate_candidate_country(
            "Argentina", "firstincolours.com",
            {"combined_text": "Office in Quezon City Philippines", "phones": ["+63-2 8635-0680"]},
        )
        self.assertEqual(result["status"], "mismatch")
        self.assertEqual(result["country"], "Philippines")

    def test_hard_excluded_country_requires_strong_company_location_evidence(self):
        direct = PDS.validate_candidate_country(
            "UAE", "example.ru",
            {"combined_text": "Dubai UAE polymer additives distributor", "phones": ["+971 4 1234567"]},
        )
        self.assertEqual(direct["status"], "confirmed")
        blocked = PDS.detect_hard_excluded_country(direct)
        self.assertTrue(blocked["blocked"])
        self.assertEqual(blocked["country"], "Russia")

        market_mention = PDS.validate_candidate_country(
            "UAE", "example.ae",
            {"combined_text": "Dubai UAE distributor exporting products to Russia", "phones": ["+971 4 1234567"]},
        )
        self.assertEqual(market_mention["status"], "confirmed")
        self.assertFalse(PDS.detect_hard_excluded_country(market_mention)["blocked"])

    def test_south_korea_rejects_slovenia_company_signals(self):
        result = PDS.validate_candidate_country(
            "South Korea", "technocom-compounds.com",
            {"combined_text": "Lesna ulica 4 3230 Sentjur SLOVENIA", "phones": ["+386 (0)41 692 463"]},
        )
        self.assertEqual(result["status"], "mismatch")
        self.assertEqual(result["country"], "Slovenia")

    def test_south_korea_rejects_israel_company_signals(self):
        research={"combined_text":"Kafrit Israel located in Kibbutz Kfar Aza", "phones":[]}
        r=PDS.validate_candidate_country("South Korea","kafrit.com",research)
        self.assertEqual(r["status"],"mismatch")
        self.assertEqual(r["country"],"Israel")

    def test_thailand_rejects_taiwan_company_signals(self):
        research={"combined_text":"NEW PRISMATIC ENTERPRISE CO., LTD. Taipei Taiwan", "phones":["+886-2-2226-1838"]}
        r=PDS.validate_candidate_country("Thailand","en.colorchange.com.tw",research)
        self.assertEqual(r["status"],"mismatch")
        self.assertEqual(r["country"],"Taiwan")

    def test_thailand_local_language_country_signal_confirms_with_th_tld(self):
        research={"combined_text":"บริษัท โกลบอล คอนเน็คชั่นส์ จำกัด ประเทศไทย", "phones":[]}
        r=PDS.validate_candidate_country("Thailand","gc.co.th",research)
        self.assertEqual(r["status"],"confirmed")
        self.assertEqual(r["country"],"Thailand")


if __name__ == "__main__":
    unittest.main()
