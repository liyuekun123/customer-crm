import os
import json
import tempfile
import unittest

import db
import prospect_discovery_run_service as RUN
import prospect_discovery_service as PDS


class ProspectDiscoveryRunTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="prospect-run-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_weekend_application_search_runs_with_hard_four_query_cap(self):
        strategy = {
            "supply_recovery": {"web_search_only": True},
            "weekend_experiment": {
                "enabled": True, "query_limit": 4,
                "query_priority": ["application", "buyer_type",
                                   "buyer_strategy", "exact"],
            },
        }
        run = RUN.create_run(
            self.conn, product_codes=["AO-1010"], country="India",
            strategy_context=strategy, created_by="daily_acquisition",
            candidate_limit=2,
        )
        order = [x["query_type"] for x in run["queries"][:4]]
        self.assertEqual(order[0], "application")
        self.assertIn("application", order[:4])
        calls = []
        out = RUN.execute_run(
            self.conn, run["id"],
            searcher=lambda query, limit=12: (calls.append(query) or []),
            researcher=lambda *_: self.fail("empty searches cannot research a website"),
        )
        self.assertEqual(out["status"], "completed")
        self.assertLessEqual(len(calls), 5,
             "four base searches and at most one bounded retry")
        self.assertEqual(out["progress"]["processed_queries"], 4)
        self.assertEqual(out["new_candidates"], 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0
        )

    def test_audited_source_buyer_icp_accepts_fibc_and_woven_packaging(self):
        signal = RUN._source_buyer_icp_signal(
            source_type="association_directory",
            buyer_fit={"fit":"target_buyer"},
            country_status="likely",
            source_text="FIBC, Woven Sacks, Woven Fabrics, Tarpaulin Manufacturer Exporter",
        )
        self.assertIsNotNone(signal)
        self.assertIn("fibc", signal["signals"])

    def test_run_saves_queries_source_urls_research_matches_and_never_creates_customer(self):
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="India")
        self.assertTrue(run["queries"])

        def searcher(query, limit=6):
            # Same domain on every query proves domain-level dedup across the run.
            return [{
                "query": query,
                "title": "Alpha Polymer Additives - India",
                "url": "https://alpha.example/products/antioxidants",
                "description": "Polymer additives distributor",
                "provider": "test",
            }]

        def researcher(website, products):
            return {
                "pages": [{
                    "url": "https://alpha.example/products",
                    "page_type": "products",
                    "text": "Antioxidant 1010 polymer additives distributor",
                    "links": [],
                }],
                "errors": [],
                "company_type": "distributor",
                "emails": ["sales@alpha.example"],
                "phones": [],
                "linkedin_url": None,
                "combined_text": "Antioxidant 1010 polymer additives distributor",
                "matches": [{
                    "product_code": "AO-1010",
                    "match_type": "strong",
                    "match_score": 40,
                    "reason": "发现目标产品/精确同义词：antioxidant 1010",
                    "evidence_count": 1,
                    "evidence": [{"source_url": "https://alpha.example/products"}],
                }],
            }

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 1)
        candidate = dict(self.conn.execute("SELECT * FROM prospect_candidates").fetchone())
        self.assertEqual(candidate["discovery_run_id"], run["id"])
        self.assertEqual(candidate["domain"], "alpha.example")
        self.assertEqual(candidate["discovery_status"], "qualified")
        self.assertEqual(candidate["total_score"], 70)  # exact 40 + distributor 20 + contact 10
        self.assertEqual(candidate["email"], "sales@alpha.example")
        evidence = [dict(r) for r in self.conn.execute(
            "SELECT * FROM prospect_evidence WHERE candidate_id=?", (candidate["id"],)
        )]
        self.assertTrue(any(x["evidence_type"] == "web_search_result" for x in evidence))
        self.assertTrue(all(x["source_url"] for x in evidence))
        match = dict(self.conn.execute(
            "SELECT * FROM prospect_product_matches WHERE candidate_id=?", (candidate["id"],)
        ).fetchone())
        self.assertEqual(match["reason"], "发现目标产品/精确同义词：antioxidant 1010")
        v2 = dict(self.conn.execute(
            "SELECT * FROM prospect_scores WHERE candidate_id=?", (candidate["id"],)
        ).fetchone())
        self.assertEqual(v2["score_version"], "v2.1")
        self.assertGreater(v2["total_score"], 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 0
        )
        saved_run = dict(self.conn.execute(
            "SELECT * FROM discovery_runs WHERE id=?", (run["id"],)
        ).fetchone())
        self.assertEqual(saved_run["status"], "completed")
        self.assertIn("antioxidant 1010", saved_run["queries_json"].lower())
        import json
        stats = json.loads(saved_run["intent_stats_json"])
        self.assertEqual(sum(x["search_results"] for x in stats.values()), len(run["queries"]))
        self.assertEqual(sum(x["website_researched"] for x in stats.values()), 1)
        self.assertEqual(sum(x["buyer_fit_target"] for x in stats.values()), 1)
        self.assertEqual(sum(x["candidates_created"] for x in stats.values()), 1)
        self.assertEqual(sum(x["qualified_created"] for x in stats.values()), 1)
        self.assertEqual(result["intent_stats"], stats)
        self.assertEqual(result["funnel_stats"]["candidate_created"], 1)
        self.assertEqual(result["funnel_stats"]["qualified_created"], 1)

    def test_discovery_saves_fetched_official_mailbox_without_approving_it(self):
        run=RUN.create_run(self.conn,product_codes=["AO-1010"],country="India")
        def searcher(query,limit=12):
            return [{
                "title":"Bayshore Polymer Compounds Private Limited",
                "url":"https://bayshore.example/products",
                "description":"Polymer masterbatch and antioxidant 1010 supplier",
            }]
        def researcher(website,products):
            page_text=(
                "Bayshore Polymer Compounds Private Limited makes "
                "polymer masterbatch with antioxidant AO-1010. "
                "Our products serve Indian plastic converters. "
                "Sales enquiries: sales@bayshore.example"
            )
            return {
                "pages":[{"url":"https://bayshore.example/contact",
                          "page_type":"contact","text":page_text,
                          "links":[]}],
                "contacts":[{
                    "email":"sales@bayshore.example",
                    "source_type":"company_contact_page",
                    "source_url":"https://bayshore.example/contact",
                    "role_type":"sales_referral","is_gateway":True,
                    "verification_status":"accepted",
                }],
                "emails":["sales@bayshore.example"],"phones":[],
                "combined_text":page_text,"company_type":"masterbatch",
                "matches":[{"product_code":"AO-1010","match_type":"strong",
                            "match_score":40,"evidence_count":1,"reason":"test"}],
            }
        out=RUN.execute_run(self.conn,run["id"],searcher=searcher,researcher=researcher)
        self.assertEqual(out["new_candidates"],1)
        row=self.conn.execute(
            "SELECT * FROM prospect_contacts WHERE candidate_id=(SELECT id FROM prospect_candidates LIMIT 1)"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["email"],"sales@bayshore.example")
        self.assertEqual(row["source_url"],"https://bayshore.example/contact")
        self.assertEqual(row["verification_status"],"likely")
        self.assertIn(row["email"],row["source_text"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)

    def test_yellow_pages_is_filtered_as_source_platform_before_research(self):
        run = RUN.create_run(self.conn, product_codes=["UV-531"], country="Vietnam")
        research_calls = []

        def searcher(query, limit=12):
            return [{
                "title": "YELLOW PAGES",
                "url": "https://yellowpages.com.vn/",
                "description": "Vietnam global B2B network for UV stabilizer suppliers and manufacturers",
                "provider": "test",
            }]

        def researcher(website, products):
            research_calls.append(website)
            raise AssertionError("yellow pages platform must be filtered before website research")

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 0)
        self.assertEqual(research_calls, [])
        self.assertGreater(result["funnel_stats"]["directory_or_portal"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prospect_candidates").fetchone()[0], 0)

    def test_exhibition_official_site_is_filtered_after_research(self):
        run = RUN.create_run(self.conn, product_codes=["UV-531"], country="Vietnam")

        def searcher(query, limit=12):
            return [{
                "title": "VietnamPlas 2026",
                "url": "https://vietnamplas.example/",
                "description": "Vietnam polymer plastics additives supplier and manufacturer event",
                "provider": "test",
            }]

        def researcher(website, products):
            text = "Exhibitor List · Visitor Registration · Book a Stand · International Exhibition · Floor Plan"
            return {
                "pages": [{"url": website, "page_type": "homepage", "text": text, "links": []}],
                "errors": [], "company_type": "distributor", "emails": ["info@vietnamplas.example"],
                "phones": [], "linkedin_url": None, "combined_text": text,
                "matches": [{
                    "product_code": "UV-531", "match_type": "strong", "match_score": 40,
                    "reason": "search/event text mentions UV-531", "evidence_count": 1,
                    "evidence": [{"source_url": website}],
                }],
            }

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 0)
        self.assertGreater(result["funnel_stats"]["directory_or_portal"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prospect_candidates").fetchone()[0], 0)

    def test_candidate_limit_hard_stops_run_at_daily_deficit(self):
        run = RUN.create_run(
            self.conn,
            product_codes=["AO-1010"],
            country="India",
            candidate_limit=2,
        )
        self.assertEqual(run["candidate_limit"], 2)
        counter = {"n": 0}

        def searcher(query, limit=12):
            rows = []
            for _ in range(5):
                counter["n"] += 1
                n = counter["n"]
                rows.append({
                    "title": f"Bounded Polymer {n} India",
                    "url": f"https://bounded{n}.example/products",
                    "description": "polymer additives distributor India",
                    "provider": "test",
                })
            return rows

        def researcher(website, products):
            return {
                "pages": [{
                    "url": website,
                    "page_type": "products",
                    "text": "India Antioxidant 1010 polymer additives distributor",
                    "links": [],
                }],
                "errors": [],
                "company_type": "distributor",
                "emails": ["sales@" + website.split("//", 1)[1].split("/", 1)[0]],
                "phones": [],
                "linkedin_url": None,
                "combined_text": "India Antioxidant 1010 polymer additives distributor",
                "matches": [{
                    "product_code": "AO-1010",
                    "match_type": "strong",
                    "match_score": 40,
                    "reason": "exact AO-1010",
                    "evidence_count": 1,
                    "evidence": [{"source_url": website}],
                }],
            }

        result = RUN.execute_run(
            self.conn, run["id"], searcher=searcher, researcher=researcher
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["new_candidates"], 2)
        self.assertEqual(result["progress"]["candidate_limit"], 2)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM prospect_candidates WHERE discovery_run_id=?",
                (run["id"],),
            ).fetchone()[0],
            2,
        )

    def test_buyer_strategy_queries_persist_and_execute_through_run_path(self):
        import json
        run = RUN.create_run(
            self.conn,
            product_codes=["BDP", "DBDPE", "BDDP", "FR-245", "BPS"],
            country="India",
        )
        saved = dict(self.conn.execute(
            "SELECT queries_json FROM discovery_runs WHERE id=?", (run["id"],)
        ).fetchone())
        queries = json.loads(saved["queries_json"])
        strategy = [q for q in queries if q.get("query_type") == "buyer_strategy"]
        self.assertTrue(strategy, queries)
        self.assertTrue(any("engineering plastics" in q["query"] for q in strategy))
        self.assertTrue(any("cable compound" in q["query"] for q in strategy))

        calls = []
        def searcher(query, limit=12):
            calls.append(query)
            return []

        result = RUN.execute_run(
            self.conn, run["id"], searcher=searcher, researcher=lambda *_: {}
        )
        self.assertEqual(result["status"], "completed")
        self.assertTrue(any(q["query"] in calls for q in strategy))
        self.assertIn("buyer_strategy", result["intent_stats"])

    def test_category_level_korea_buyer_is_retained_without_exact_ao_claim(self):
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="South Korea")

        def searcher(query, limit=12):
            return [{
                "title": "Wiseman Co., Ltd.",
                "url": "https://wisemanco.kr/",
                "description": "Engineering plastics and additives distributor Korea",
                "provider": "test",
            }]

        def researcher(website, products):
            return {
                "pages": [{
                    "url": "https://wisemanco.kr/",
                    "page_type": "homepage",
                    "text": "Wiseman Co., Ltd. Seoul South Korea. Global partner for supply of engineering plastics and additives.",
                    "links": [],
                }],
                "errors": [],
                "company_type": "distributor",
                "emails": ["info@wisemanco.kr"],
                "phones": ["+82 2 6303 0090"],
                "linkedin_url": None,
                "combined_text": "Wiseman Co., Ltd. Seoul South Korea. Global partner for supply of engineering plastics and additives.",
                "matches": [{
                    "product_code": "AO-1010",
                    "match_type": "weak",
                    "match_score": 5,
                    "reason": "仅发现泛行业信号：plastics",
                    "evidence_count": 1,
                    "evidence": [],
                }],
            }

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 1)
        self.assertEqual(result["qualified_candidates"], 0)
        self.assertEqual(result["funnel_stats"]["category_opportunity_retained"], 0)
        self.assertEqual(result["funnel_stats"]["candidate_signal_retained"], 1)
        candidate = dict(self.conn.execute(
            "SELECT * FROM prospect_candidates WHERE discovery_run_id=?", (run["id"],)
        ).fetchone())
        self.assertEqual(candidate["buyer_fit"], "distributor_buyer")
        self.assertIsNone(self.conn.execute(
            "SELECT * FROM prospect_product_matches WHERE candidate_id=?", (candidate["id"],)
        ).fetchone())
        self.assertIsNone(self.conn.execute(
            """SELECT 1 FROM prospect_evidence
               WHERE candidate_id=? AND evidence_type='category_opportunity'""",
            (candidate["id"],),
        ).fetchone())
        signal = dict(self.conn.execute(
            """SELECT source_title,raw_text FROM prospect_evidence
               WHERE candidate_id=? AND evidence_type='candidate_signal'""",
            (candidate["id"],),
        ).fetchone())
        self.assertEqual(signal["source_title"], "Polymer additives buyer/importer")
        self.assertIn("没有足够证据归入任何所选产品类别", signal["raw_text"])
        self.assertLess(candidate["total_score"], 60)

    def test_dynamic_research_budget_expands_dense_commercial_query(self):
        rows = [
            {"title": f"Polymer Distributor {i}", "url": f"https://p{i}.example/",
             "description": "polymer additives distributor company"}
            for i in range(8)
        ]
        self.assertEqual(RUN._effective_research_budget(3, rows, "generic_distributor"), 6)
        self.assertEqual(RUN._effective_research_budget(3, rows[:2], "generic_distributor"), 3)

    def test_middle_dot_seo_title_is_reduced_to_company_name(self):
        self.assertEqual(
            RUN._company_name_from_result(
                "Pigmentos Quimicos · Masterbatch & Additives for Plastic · Mexico",
                "pigmentosquimicos.com",
            ),
            "Pigmentos Quimicos",
        )

    def test_generic_search_title_uses_brand_segment_or_domain_brand(self):
        self.assertEqual(RUN._company_name_from_result("Company | HKC", "hkc-mb.com"), "HKC")
        self.assertEqual(
            RUN._company_name_from_result(
                "Plastic Compounding Korea | Plastic Colorant Suppliers ... - Samacolor",
                "samacolor.com",
            ),
            "Samacolor",
        )
        self.assertEqual(
            RUN._company_name_from_result("Welcome to DB CHEM & DONGBANG CHEMICAL Co., Ltd.", "dongbangcolor.com"),
            "DB CHEM & DONGBANG CHEMICAL Co., Ltd.",
        )
        self.assertTrue(RUN._excluded_host("company-listing.org"))
        self.assertTrue(RUN._excluded_host("korea.tradekey.com"))
        self.assertTrue(RUN._looks_like_generic_page_title("Top 7 Reputable Plastic Additives Suppliers"))
        self.assertTrue(RUN._looks_like_generic_page_title("Search News Contact Welcome VJCHEM"))
        self.assertTrue(RUN._looks_like_generic_page_title("Birthday. This is our company update"))
        self.assertFalse(RUN._looks_like_generic_page_title("DB CHEM & DONGBANG CHEMICAL Co., Ltd."))

    def test_legal_company_name_is_trimmed_before_navigation_text(self):
        research={"pages":[{"page_type":"homepage","text":"TANAWAT (2001) IMPORT EXPORT CO.,LTD Menu Close About Us PRODUCT PP - Polypropylene CONTACT +66 2 867 7771"}]}
        self.assertEqual(
            RUN._company_name_from_research("Tanawat (2001) Import Export Co.,Ltd","tanawat2001.com",research),
            "TANAWAT (2001) IMPORT EXPORT CO.,LTD",
        )

    def test_masterbatch_global_marketing_sentence_resolves_to_domain_brand(self):
        research={"pages":[{"page_type":"homepage","text":"Home - Masterbatch Global Welcome to your premier key for Indonesian Masterbatch Manufacturer. At Masterbatch Global, we specialize in high-quality masterbatch solutions."}]}
        self.assertEqual(
            RUN._company_name_from_research("Home", "masterbatchglobal.com", research),
            "Masterbatch Global",
        )

    def test_babanplastic_homepage_tagline_does_not_become_company_name(self):
        title="Welcome to BabanPlastic Where Ordinary Polymers Become Extraordinary Materials At BabanPlastic"
        homepage=(
            "BabanPlastic | Polymer Compounding Manufacturer India | Custom Plastic Solutions "
            "BabanPlastic Home About us Products Polymer Compounds "
            "Welcome to BabanPlastic Where Ordinary Polymers Become Extraordinary Materials "
            "At BabanPlastic, we specialize in polymer compounding."
        )
        research={"pages":[{"page_type":"homepage","text":homepage}]}
        self.assertEqual(RUN._explicit_company_name_from_text(homepage),"BabanPlastic")
        self.assertEqual(RUN._company_name_from_result(title,"babanplastic.com"),"BabanPlastic")
        researched=RUN._company_name_from_research(title,"babanplastic.com",research)
        self.assertEqual(researched,"BabanPlastic")
        self.assertEqual(
            RUN._final_candidate_company_name(
                researched,"babanplastic.com",research,search_result_title=title),
            "BabanPlastic")

    def test_domain_brand_trims_trailing_title_punctuation(self):
        research={"pages":[{"page_type":"homepage","text":"Colour Systems- Masterbatch solutions for plastics"}]}
        self.assertEqual(
            RUN._company_name_from_research("Colour Systems-", "coloursystems.co.za", research),
            "Colour Systems",
        )

    def test_leading_homepage_brand_keeps_meaningful_prefix_before_domain_brand(self):
        colour={"pages":[{"page_type":"homepage","text":"Performance Colour Systems- Leading masterbatch manufacturer in Africa"}]}
        compounders={"pages":[{"page_type":"homepage","text":"Continental Compounders: Plastic compounding specialists"}]}
        self.assertEqual(RUN._company_name_from_research("Colour Systems", "coloursystems.co.za", colour), "Performance Colour Systems")
        self.assertEqual(RUN._company_name_from_research("Compounders", "compounders.co.za", compounders), "Continental Compounders")

    def test_candidate_phone_prefers_target_country_or_local_number_over_foreign_agency(self):
        phones=["+260 21 123 4595", "+263 77 463 0707", "011 975 0222", "021 552 0627"]
        self.assertEqual(RUN._preferred_phone_for_country(phones, "South Africa"), "011 975 0222")
        self.assertEqual(RUN._preferred_phone_for_country(["+27 11 961 2700", "+260 21 123 4595"], "South Africa"), "+27 11 961 2700")

    def test_candidate_email_prefers_business_company_domain_over_hr_and_external_agency(self):
        emails=["hr@masterbatch.co.za", "info@masterbatch.co.za", "richard@ringroadinvestments.com"]
        self.assertEqual(RUN._preferred_email_for_domain(emails, "masterbatch.co.za"), "info@masterbatch.co.za")
        self.assertEqual(RUN._preferred_email_for_domain(["jobs@example.com", "person@example.com"], "example.com"), "person@example.com")

    def test_pigment_distribution_does_not_turn_masterbatch_manufacturer_into_distributor(self):
        text=(
            "Indonesian Masterbatch Manufacturer. Masterbatch Global produces masterbatch with "
            "uniform pigment distribution and excellent dispersion stability."
        )
        self.assertEqual(PDS.classify_company_type(text), "masterbatch")
        self.assertEqual(PDS.classify_company_type("Global chemical distribution solutions and polymer supply"), "distributor")

    def test_js_empty_korea_masterbatch_site_can_use_origin_snippet_as_review_clue(self):
        import json
        run = RUN.create_run(self.conn, product_codes=["UV-531"], country="South Korea")
        queries = [{"product_code":"UV-531","country":"South Korea","query":"hkc buyer","query_type":"buyer_type"}]
        self.conn.execute("UPDATE discovery_runs SET queries_json=? WHERE id=?", (json.dumps(queries), run["id"]))
        self.conn.commit()

        def searcher(query, limit=12):
            return [{
                "title":"Company | HKC","url":"https://www.hkc-mb.com/en/company-hkc/",
                "description":"HKC Hankook Chemical is a leading masterbatch manufacturer in Korea, providing domestic and overseas plastics industry with high quality masterbatches and additive masterbatches.",
                "provider":"test",
            }]

        def researcher(website, products):
            return {"pages":[],"matches":[],"company_type":None,"emails":[],"phones":[],"linkedin_url":None,"combined_text":""}

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 1)
        candidate = dict(self.conn.execute("SELECT * FROM prospect_candidates").fetchone())
        self.assertEqual(candidate["company_name"], "HKC Hankook Chemical")
        self.assertEqual(candidate["country_validation_status"], "unknown")
        self.assertEqual(candidate["company_type"], "masterbatch")
        self.assertEqual(candidate["buyer_fit"], "target_buyer")
        self.assertIsNone(self.conn.execute(
            "SELECT * FROM prospect_product_matches WHERE candidate_id=?", (candidate["id"],)
        ).fetchone())
        opportunity = dict(self.conn.execute(
            """SELECT source_title,raw_text FROM prospect_evidence
               WHERE candidate_id=? AND evidence_type='category_opportunity'""",
            (candidate["id"],),
        ).fetchone())
        self.assertEqual(opportunity["source_title"], "UV Absorber")
        self.assertIn("没有足够证据把机会归到所选具体牌号", opportunity["raw_text"])

    def test_js_empty_korea_snippet_can_restore_explicit_corporate_name(self):
        import json
        run = RUN.create_run(self.conn, product_codes=["UV-531"], country="South Korea")
        queries = [{"product_code":"UV-531","country":"South Korea","query":"samhwa buyer","query_type":"buyer_type"}]
        self.conn.execute("UPDATE discovery_runs SET queries_json=? WHERE id=?", (json.dumps(queries), run["id"]))
        self.conn.commit()

        def searcher(query, limit=12):
            return [{
                "title":"Masterbatch Manufacturer with 36 years | (주)삼화기업","url":"https://www.samtech.kr/en/blog_cp/masterbatch_manufacturer/",
                "description":"Korea's Largest MASTERBATCH Manufacturer. SAMHWA CORPORATION is a leader in the manufacturing of masterbatch for plastics and rubber.",
                "provider":"test",
            }]

        def researcher(website, products):
            return {"pages":[],"matches":[],"company_type":None,"emails":[],"phones":[],"linkedin_url":None,"combined_text":""}

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 1)
        candidate = dict(self.conn.execute("SELECT * FROM prospect_candidates").fetchone())
        self.assertEqual(candidate["company_name"], "Samhwa Corporation")
        self.assertEqual(candidate["country_validation_status"], "likely")
        self.assertEqual(candidate["company_type"], "masterbatch")

    def test_js_empty_korea_application_snippet_allows_medium15_only_for_masterbatch(self):
        import json
        run = RUN.create_run(self.conn, product_codes=["UV-531"], country="South Korea")
        queries = [{"product_code":"UV-531","country":"South Korea","query":"samacolor pvc","query_type":"application"}]
        self.conn.execute("UPDATE discovery_runs SET queries_json=? WHERE id=?", (json.dumps(queries), run["id"]))
        self.conn.commit()

        def searcher(query, limit=12):
            return [{
                "title":"Plastic Compounding Korea | Samacolor","url":"https://www.samacolor.com/masterbatch-general-compounds.php",
                "description":"Samacolor is a plastic colorant supplier in Korea. We provide general masterbatch color compounds and engineering plastics compounds.",
                "provider":"test",
            }]

        def researcher(website, products):
            return {"pages":[],"matches":[],"company_type":None,"emails":[],"phones":[],"linkedin_url":None,"combined_text":""}

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 1)
        candidate = dict(self.conn.execute("SELECT * FROM prospect_candidates").fetchone())
        self.assertEqual(candidate["company_name"], "Samacolor")
        self.assertEqual(candidate["company_type"], "masterbatch")
        self.assertIsNone(self.conn.execute(
            "SELECT * FROM prospect_product_matches WHERE candidate_id=?", (candidate["id"],)
        ).fetchone())
        opportunity = dict(self.conn.execute(
            """SELECT source_title,raw_text FROM prospect_evidence
               WHERE candidate_id=? AND evidence_type='category_opportunity'""",
            (candidate["id"],),
        ).fetchone())
        self.assertEqual(opportunity["source_title"], "UV Absorber")

    def test_sparse_confirmed_local_site_can_use_official_domain_search_snippet_as_review_clue(self):
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="Argentina")

        def searcher(query, limit=6):
            return [{
                "title": "JPC Argentina | Additives for polymers",
                "url": "https://www.jpc.com.ar/",
                "description": "JPC is the exclusive distributor for Mercosur of additives and masterbatches for polymers.",
                "provider": "test",
            }]

        def researcher(website, products):
            return {
                "pages": [{"url": website, "page_type": "homepage", "text": "JPC Argentina | Aditivos para polímeros", "links": []}],
                "matches": [], "company_type": None, "emails": [], "phones": [],
                "linkedin_url": None, "combined_text": "JPC Argentina | Aditivos para polímeros",
            }

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 1)
        candidate = dict(self.conn.execute("SELECT * FROM prospect_candidates").fetchone())
        self.assertEqual(candidate["country_validation_status"], "confirmed")
        self.assertEqual(candidate["company_type"], "distributor")
        self.assertEqual(candidate["buyer_fit"], "distributor_buyer")
        self.assertIsNone(self.conn.execute(
            "SELECT * FROM prospect_product_matches WHERE candidate_id=?", (candidate["id"],)
        ).fetchone())
        self.assertIsNone(self.conn.execute(
            """SELECT 1 FROM prospect_evidence
               WHERE candidate_id=? AND evidence_type='category_opportunity'""",
            (candidate["id"],),
        ).fetchone())
        signal = dict(self.conn.execute(
            """SELECT source_title FROM prospect_evidence
               WHERE candidate_id=? AND evidence_type='candidate_signal'""",
            (candidate["id"],),
        ).fetchone())
        self.assertEqual(signal["source_title"], "Polymer additives buyer/importer")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 0)

    def test_confirmed_brazil_distributor_can_use_buyer_type_additives_snippet_as_review_clue(self):
        import json
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="Brazil")
        queries = [{"product_code":"AO-1010","country":"Brazil","query":"farbia buyer","query_type":"buyer_type"}]
        self.conn.execute("UPDATE discovery_runs SET queries_json=? WHERE id=?", (json.dumps(queries), run["id"]))
        self.conn.commit()

        def searcher(query, limit=12):
            return [{
                "title":"Home | Farbia","url":"https://www.farbia.com.br/en",
                "description":"With a vast network of suppliers around the world, we provide high-quality chemicals, polymers, additives and industrial solutions to the Brazilian market.",
                "provider":"test",
            }]

        def researcher(website, products):
            text = (
                "Farbia São Paulo Brasil. Com uma ampla rede de relacionamento com fornecedores ao redor do mundo, "
                "somos especialistas no fornecimento de produtos químicos, polímeros e soluções industriais. "
                "Fornecemos produtos químicos essenciais e polímeros como polietileno e polipropileno."
            )
            return {
                "pages":[{"url":website,"page_type":"homepage","text":text,"links":[]}],
                "matches":[{"product_code":"AO-1010","match_type":"weak","match_score":5,"reason":"chemicals","evidence_count":1,"evidence":[]}],
                "company_type":PDS.classify_company_type(text),"emails":[],"phones":["+55 11 4552-6882"],
                "linkedin_url":None,"combined_text":text,
            }

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 1)
        candidate = dict(self.conn.execute("SELECT * FROM prospect_candidates").fetchone())
        self.assertEqual(candidate["country_validation_status"], "confirmed")
        self.assertEqual(candidate["company_type"], "distributor")
        self.assertEqual(candidate["buyer_fit"], "distributor_buyer")
        self.assertIsNone(self.conn.execute(
            "SELECT * FROM prospect_product_matches WHERE candidate_id=?", (candidate["id"],)
        ).fetchone())
        self.assertIsNone(self.conn.execute(
            """SELECT 1 FROM prospect_evidence
               WHERE candidate_id=? AND evidence_type='category_opportunity'""",
            (candidate["id"],),
        ).fetchone())
        signal = dict(self.conn.execute(
            """SELECT source_title FROM prospect_evidence
               WHERE candidate_id=? AND evidence_type='candidate_signal'""",
            (candidate["id"],),
        ).fetchone())
        self.assertEqual(signal["source_title"], "Polymer additives buyer/importer")

    def test_sparse_local_domain_can_retry_later_stronger_query(self):
        import json
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="Argentina")
        queries = [
            {"product_code":"AO-1010","country":"Argentina","query":"weak jpc 1","query_type":"generic_distributor"},
            {"product_code":"AO-1010","country":"Argentina","query":"weak jpc 2","query_type":"generic_supplier"},
            {"product_code":"AO-1010","country":"Argentina","query":"weak jpc 3","query_type":"generic_distributor"},
            {"product_code":"AO-1010","country":"Argentina","query":"strong jpc","query_type":"buyer_type"},
        ]
        self.conn.execute("UPDATE discovery_runs SET queries_json=? WHERE id=?", (json.dumps(queries), run["id"]))
        self.conn.commit()

        def searcher(query, limit=12):
            description = (
                "JPC is the exclusive distributor for Mercosur of additives and masterbatches for polymers."
                if query == "strong jpc" else
                "The largest portfolio of polymer additives on the market, without managing multiple suppliers."
            )
            return [{"title":"JPC Argentina | Additives for polymers","url":"https://www.jpc.com.ar/","description":description,"provider":"test"}]

        def researcher(website, products):
            return {
                "pages":[{"url":website,"page_type":"homepage","text":"JPC Argentina | Aditivos para polímeros","links":[]}],
                "matches":[],"company_type":None,"emails":[],"phones":[],"linkedin_url":None,
                "combined_text":"JPC Argentina | Aditivos para polímeros",
            }

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 1)
        self.assertEqual(result["funnel_stats"]["sparse_site_retry"], 3)
        candidate = dict(self.conn.execute("SELECT * FROM prospect_candidates").fetchone())
        self.assertEqual(candidate["domain"], "jpc.com.ar")
        self.assertEqual(candidate["buyer_fit"], "distributor_buyer")

    def test_research_budget_skipped_domain_is_not_locked_out_of_later_query(self):
        import json
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="Argentina")
        queries = [
            {"product_code":"AO-1010","country":"Argentina","query":"crowded","query_type":"generic_distributor"},
            {"product_code":"AO-1010","country":"Argentina","query":"focused","query_type":"buyer_type"},
        ]
        self.conn.execute("UPDATE discovery_runs SET queries_json=? WHERE id=?", (json.dumps(queries), run["id"]))
        self.conn.commit()

        def searcher(query, limit=12):
            if query == "crowded":
                rows=[]
                for i in range(7):
                    rows.append({"title":f"Noise {i} Supplier","url":f"https://noise{i}.com.ar/","description":"polymer additives supplier Argentina","provider":"test"})
                rows.append({"title":"JPC Argentina","url":"https://www.jpc.com.ar/","description":"polymer additives distributor Argentina","provider":"test"})
                return rows
            return [{"title":"JPC Argentina","url":"https://www.jpc.com.ar/","description":"polymer additives distributor Argentina","provider":"test"}]

        def researcher(website, products):
            if "jpc.com.ar" in website:
                return {
                    "pages":[{"url":website,"page_type":"homepage","text":"JPC Argentina antioxidant 1010 polymer additives distributor","links":[]}],
                    "matches":[{"product_code":"AO-1010","match_type":"strong","match_score":40,"reason":"exact","evidence_count":1,"evidence":[]}],
                    "company_type":"distributor","emails":[],"phones":[],"linkedin_url":None,
                    "combined_text":"JPC Argentina antioxidant 1010 polymer additives distributor",
                }
            return {
                "pages":[{"url":website,"page_type":"homepage","text":"Argentina chemicals supplier","links":[]}],
                "matches":[],"company_type":"distributor","emails":[],"phones":[],"linkedin_url":None,
                "combined_text":"Argentina chemicals supplier",
            }

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["funnel_stats"]["research_budget_skipped"], 2)
        self.assertEqual(result["new_candidates"], 1)
        candidate = dict(self.conn.execute("SELECT * FROM prospect_candidates").fetchone())
        self.assertEqual(candidate["domain"], "jpc.com.ar")

    def test_stable_source_learning_prioritizes_one_result_slot_without_suppressing_sources(self):
        import json
        RUN.PSET.save_settings(
            self.conn,
            {"core":{"qualified_threshold":60,"review_threshold":45,"website_research_budget":1}},
        )
        strategy = {
            "source_directions": {"source-b": "increase"},
            "mutates_settings": False,
        }
        run = RUN.create_run(
            self.conn, product_codes=["AO-1010"], country="India", strategy_context=strategy,
        )
        query = [{"product_code":"AO-1010","country":"India","query":"two sources","query_type":"exact"}]
        self.conn.execute("UPDATE discovery_runs SET queries_json=? WHERE id=?", (json.dumps(query), run["id"]))
        self.conn.commit()

        def searcher(query, limit=12):
            return [
                {"title":"Alpha Chemicals","url":"https://alpha-source.example/","description":"polymer additives distributor India","provider":"source-a"},
                {"title":"Beta Polymers","url":"https://beta-source.example/","description":"polymer additives distributor India","provider":"source-b"},
            ]

        researched = []
        def researcher(website, products):
            researched.append(website)
            if "beta-source.example" in website:
                return {
                    "pages":[{"url":website,"page_type":"products","text":"India AO-1010 polymer additives distributor","links":[]}],
                    "matches":[{"product_code":"AO-1010","match_type":"strong","match_score":40,"reason":"exact","evidence_count":1,"evidence":[]}],
                    "company_type":"distributor","emails":["sales@beta-source.example"],"phones":[],"linkedin_url":None,
                    "combined_text":"India AO-1010 polymer additives distributor",
                }
            return {
                "pages":[{"url":website,"page_type":"homepage","text":"India polymer distributor","links":[]}],
                "matches":[],"company_type":"distributor","emails":[],"phones":[],"linkedin_url":None,
                "combined_text":"India polymer distributor",
            }

        out = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(researched, ["https://beta-source.example/"])
        self.assertEqual(out["new_candidates"], 1)
        candidate = dict(self.conn.execute("SELECT domain FROM prospect_candidates").fetchone())
        self.assertEqual(candidate["domain"], "beta-source.example")
        progress = json.loads(self.conn.execute(
            "SELECT progress_json FROM discovery_runs WHERE id=?", (run["id"],)
        ).fetchone()[0])
        self.assertEqual(progress["source_allocation_runtime"]["directions"], {"source-b": "increase"})
        self.assertFalse(progress["source_allocation_runtime"]["suppresses_sources"])

    def test_product_sentence_is_not_mistaken_for_company_identity(self):
        research={"pages":[{"page_type":"homepage","text":"Purging Agent is an efficient solution for plastic production. KASAKATA MASTERBATCH provides additives."}]}
        self.assertEqual(RUN._company_name_from_research("Kasakata Masterbatch", "kasakata.co.id", research), "KASAKATA")

    def test_search_prefilter_rejects_nonindustrial_articles_and_keeps_commercial_results(self):
        health = {"title":"Antioxidants Explained in Simple Terms - Healthline","description":"Nutrition and health"}
        self.assertFalse(RUN._commercial_search_result(health,"healthline.com"))
        article = {"title":"What Are Antioxidants?","description":"nutrition guide"}
        self.assertFalse(RUN._commercial_search_result(article,"example.org"))
        supplier = {"title":"ABC Chemicals Pvt Ltd","description":"polymer additives distributor and antioxidant supplier"}
        self.assertTrue(RUN._commercial_search_result(supplier,"abc-chemicals.in"))
        korean_distributor_page = {
            "title": "Polyadchem",
            "url": "https://polyadchem.co.kr/",
            "description": "한국BASF사의 공식 대리점으로 플라스틱 첨가제와 산화방지제 솔루션을 제공합니다.",
        }
        self.assertTrue(
            RUN._commercial_search_result(
                korean_distributor_page, "polyadchem.co.kr", "generic_distributor"
            )
        )
        korean_company_product = {
            "title": "원진화성 (플라스틱,마스터배치,컴파운드,드라이컬러)",
            "url": "https://www.wonjinhwasung.com",
            "description": "MASTER BATCH 마스터배치 COMPOUND 컴파운드 DRY COLOR 드라이컬러",
        }
        self.assertTrue(
            RUN._commercial_search_result(
                korean_company_product, "wonjinhwasung.com", "application"
            )
        )
        korean_company_product2 = {
            "title": "Master Batch | ㈜KC케미칼",
            "url": "https://www.kc-color.co.kr/KCbbs/content.php?co_id=ko_prod2",
            "description": "PVC PP PE PS ABS PC 플라스틱 수지용 마스터배치",
        }
        self.assertTrue(
            RUN._commercial_search_result(
                korean_company_product2, "kc-color.co.kr", "application"
            )
        )
        korean_faq = {
            "title": "마스터배치와 컴파운드 수지의 차이점은 무엇인가요? > 자주묻는 질문",
            "url": "https://e-ksc.com/bbs/board.php?bo_table=faq&wr_id=3",
            "description": "마스터배치는 색소나 첨가제가 농축된 혼합물입니다.",
        }
        self.assertFalse(
            RUN._commercial_search_result(korean_faq, "e-ksc.com", "application")
        )
        korean_blog = {
            "title": "마스터배치와 컴파운드의 산업 활용 비교 : 네이버 블로그",
            "url": "https://m.blog.naver.com/example/123",
            "description": "마스터배치 컴파운드 첨가제",
        }
        self.assertFalse(
            RUN._commercial_search_result(korean_blog, "m.blog.naver.com", "application")
        )
        calculator = {"title":"Compound Interest Calculator","description":"Calculate compound interest online"}
        self.assertFalse(RUN._commercial_search_result(calculator,"thecalculatorsite.com"))
        defi = {"title":"Compound","description":"Open financial protocol"}
        self.assertFalse(RUN._commercial_search_result(defi,"compound.finance"))
        self.assertTrue(RUN._excluded_host("ao .com"))
        polymer_article = {"title":"What is Polypropylene Plastic & What is it Used For?","description":"Polymer material guide"}
        self.assertFalse(RUN._commercial_search_result(polymer_article,"example-materials.com"))
        exact_product_page = {"title":"Antioxidant 1010","description":"Polymer antioxidant for PP and PE"}
        self.assertTrue(RUN._commercial_search_result(exact_product_page,"real-chem.example","exact"))
        self.assertFalse(RUN._commercial_search_result(exact_product_page,"real-chem.example","application"))
        terse_exact = {"title":"AO-1010","description":"Available in India"}
        self.assertTrue(RUN._commercial_search_result(terse_exact,"real-chem.example","exact"))
        self.assertFalse(RUN._commercial_search_result(terse_exact,"tradeindia.com","exact"))
        self.assertFalse(RUN._commercial_search_result(terse_exact,"healthvermont.gov","exact"))
        self.assertFalse(RUN._commercial_search_result(terse_exact,"example.gov.in","exact"))
        self.assertFalse(RUN._commercial_search_result(terse_exact,"example.ac.in","exact"))

    def test_korean_cctld_sparse_fallback_uses_official_search_snippet_as_weak_evidence(self):
        products = PDS.load_active_products(self.conn, ["AO-1010"])
        research = {
            "pages": [],
            "matches": [],
            "combined_text": "",
            "company_type": None,
            "emails": [],
            "phones": [],
            "errors": [{"error": "self-signed certificate"}],
        }
        result = {
            "title": "Polyadchem",
            "url": "https://polyadchem.co.kr/",
            "description": (
                "한국BASF사의 공식 대리점으로 플라스틱 첨가제와 "
                "산화방지제 솔루션을 제공합니다."
            ),
        }
        country = {
            "status": "likely",
            "country": "South Korea",
            "reason": "단일 TLD signal",
            "signals": [{"kind": "tld", "value": ".kr"}],
        }
        out = RUN._apply_sparse_site_search_fallback(
            research, result, products, country,
            current_product_code="AO-1010",
            query_type="generic_distributor",
            target_country="South Korea",
        )
        self.assertTrue(out.get("search_snippet_fallback"))
        self.assertEqual(out.get("company_type"), "distributor")
        self.assertEqual(out.get("matches"), [])
        self.assertTrue(out.get("candidate_support_text"))
        self.assertEqual(country["status"], "likely")

    def test_application_only_manufacturer_is_not_kept_in_candidate_pool(self):
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="India")
        def searcher(query, limit=6):
            return [{"title":"ABC Plastics Manufacturer","url":"https://article.example/polyethylene","description":"polymer manufacturer polyethylene","provider":"test"}]
        def researcher(website, products):
            return {
                "pages":[{"url":"https://article.example/polyethylene","page_type":"homepage","text":"polyethylene plastic manufacturer","links":[]}],
                "matches":[{"product_code":"AO-1010","match_type":"medium","match_score":15,"reason":"application only","evidence_count":1,"evidence":[]}],
                "company_type":"manufacturer","emails":[],"phones":[],"linkedin_url":None,
                "combined_text":"polyethylene plastic manufacturer",
            }
        result=RUN.execute_run(self.conn,run["id"],searcher=searcher,researcher=researcher)
        self.assertEqual(result["new_candidates"],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prospect_candidates").fetchone()[0],0)
        self.assertGreaterEqual(result["funnel_stats"]["no_worthy_product_match"], 1)

    def test_existing_prospect_is_enriched_with_new_product_instead_of_discarded(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,country,target_country,website,domain,
                 company_type,buyer_fit,country_validation_status,review_priority,
                 discovery_status,total_score,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "PRO-KR", "Korea Masterbatch Co.", "korea masterbatch", "South Korea",
                "South Korea", "https://koreamb.co.kr/", "koreamb.co.kr",
                "masterbatch", "target_buyer", "confirmed", 50,
                "discovered", 15, now, now,
            ),
        )
        self.conn.execute(
            """INSERT INTO prospect_product_matches(
                 id,candidate_id,product_code,match_type,match_score,reason,
                 evidence_count,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            ("PMT-UV", "PRO-KR", "UV-531", "medium", 15, "prior UV discovery", 1, now, now),
        )
        self.conn.commit()

        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="South Korea")

        def searcher(query, limit=12):
            return [{
                "title": "Korea Masterbatch Co.",
                "url": "https://koreamb.co.kr/products",
                "description": "polypropylene masterbatch compound manufacturer South Korea",
                "provider": "test",
            }]

        def researcher(website, products):
            return {
                "pages": [{
                    "url": "https://koreamb.co.kr/products",
                    "page_type": "products",
                    "text": "Korea Masterbatch Co. polypropylene masterbatch and polymer compound manufacturer in South Korea.",
                    "links": [],
                }],
                "matches": [{
                    "product_code": "AO-1010",
                    "match_type": "strong",
                    "match_score": 40,
                    "reason": "exact antioxidant 1010 evidence",
                    "evidence_count": 1,
                    "evidence": [{
                        "source_url": "https://koreamb.co.kr/products",
                        "page_type": "products",
                        "reason": "antioxidant 1010",
                        "matched_terms": ["antioxidant 1010"],
                        "match_type": "strong",
                    }],
                }],
                "company_type": "masterbatch",
                "emails": ["sales@koreamb.co.kr"],
                "phones": [],
                "linkedin_url": None,
                "combined_text": "Korea Masterbatch Co. polypropylene masterbatch and polymer compound manufacturer in South Korea.",
            }

        result = RUN.execute_run(
            self.conn, run["id"], searcher=searcher, researcher=researcher
        )
        self.assertEqual(result["new_candidates"], 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM prospect_candidates").fetchone()[0],
            1,
        )
        codes = {
            r["product_code"]
            for r in self.conn.execute(
                "SELECT product_code FROM prospect_product_matches WHERE candidate_id='PRO-KR'"
            )
        }
        self.assertEqual(codes, {"UV-531", "AO-1010"})
        self.assertEqual(result["funnel_stats"]["existing_prospect_enriched"], 1)
        self.assertEqual(result["funnel_stats"]["candidate_created"], 0)
        ao = dict(self.conn.execute(
            """SELECT * FROM prospect_product_matches
               WHERE candidate_id='PRO-KR' AND product_code='AO-1010'"""
        ).fetchone())
        self.assertEqual(ao["match_type"], "strong")
        evidence = [
            dict(r) for r in self.conn.execute(
                """SELECT * FROM prospect_evidence
                   WHERE candidate_id='PRO-KR' AND product_code='AO-1010'"""
            )
        ]
        self.assertTrue(evidence)

    def test_existing_country_prospect_is_enriched_without_search_rehit(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,country,target_country,website,domain,
                 company_type,buyer_fit,country_validation_status,review_priority,
                 discovery_status,total_score,description,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "PRO-CACHED", "Cached Korea Masterbatch", "cached korea masterbatch",
                None, "South Korea", "https://cachedmb.example/", "cachedmb.example",
                "masterbatch", "target_buyer", "unknown", 45,
                "discovered", 20,
                None,
                now, now,
            ),
        )
        self.conn.execute(
            """INSERT INTO prospect_product_matches(
                 id,candidate_id,product_code,match_type,match_score,reason,evidence_count,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            ("PMT-CACHED-UV", "PRO-CACHED", "UV-531", "medium", 15, "prior UV discovery", 1, now, now),
        )
        import json
        self.conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,product_code,evidence_type,source_url,source_title,raw_text,confidence,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                "PEV-CACHED", "PRO-CACHED", "UV-531", "web_search_result",
                "https://cachedmb.example/", "Cached Korea Masterbatch",
                json.dumps({
                    "query": "UV-531 masterbatch supplier South Korea",
                    "description": "Cached Korea Masterbatch manufactures polypropylene masterbatch and polymer compounds.",
                }),
                0.55, now,
            ),
        )
        self.conn.commit()
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="South Korea")

        def searcher(query, limit=12):
            return []

        def researcher(website, products):
            raise AssertionError("proactive cached rescan must not require a new website fetch")

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        codes = {
            r["product_code"]
            for r in self.conn.execute(
                "SELECT product_code FROM prospect_product_matches WHERE candidate_id='PRO-CACHED'"
            )
        }
        self.assertEqual(codes, {"UV-531"})
        self.assertIsNone(self.conn.execute(
            """SELECT 1 FROM prospect_product_matches
               WHERE candidate_id='PRO-CACHED' AND product_code='AO-1010'"""
        ).fetchone())
        opportunity = dict(self.conn.execute(
            """SELECT source_title,raw_text FROM prospect_evidence
               WHERE candidate_id='PRO-CACHED' AND evidence_type='category_opportunity'"""
        ).fetchone())
        self.assertEqual(opportunity["source_title"], "Antioxidant")
        self.assertIn("没有足够证据把机会归到所选具体牌号", opportunity["raw_text"])
        self.assertGreaterEqual(result["funnel_stats"]["existing_prospect_proactive_scanned"], 1)
        self.assertGreaterEqual(result["funnel_stats"]["existing_prospect_proactive_enriched"], 1)
        self.assertGreaterEqual(result["funnel_stats"]["existing_prospect_enriched"], 1)
        saved = dict(self.conn.execute("SELECT progress_json FROM discovery_runs WHERE id=?", (run["id"],)).fetchone())
        self.assertTrue(json.loads(saved["progress_json"])["existing_prospect_rescan_done"])

    def test_cross_category_rescan_keeps_category_opportunities_out_of_product_matches(self):
        import json
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,country,target_country,website,domain,
                 company_type,buyer_fit,country_validation_status,review_priority,
                 discovery_status,total_score,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "PRO-CROSS", "Korea Generic Masterbatch", "korea generic masterbatch",
                "South Korea", "South Korea", "https://cross-mb.co.kr/", "cross-mb.co.kr",
                "masterbatch", "target_buyer", "confirmed", 50,
                "discovered", 15, now, now,
            ),
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,product_code,evidence_type,source_url,source_title,raw_text,confidence,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                "PEV-CROSS", "PRO-CROSS", "UV-531", "web_search_result",
                "https://cross-mb.co.kr/", "Korea Generic Masterbatch",
                json.dumps({
                    "query": "old UV query must not become evidence",
                    "description": "South Korea manufacturer of polypropylene masterbatch and polymer compounds.",
                }),
                0.55, now,
            ),
        )
        self.conn.commit()

        run = RUN.create_run(
            self.conn, product_codes=["AO-168", "BDP", "BDDP"], country="South Korea"
        )
        result = RUN.execute_run(self.conn, run["id"], searcher=lambda q, limit=12: [])
        selected_matches = self.conn.execute(
            """SELECT product_code FROM prospect_product_matches
               WHERE candidate_id='PRO-CROSS' AND product_code IN ('AO-168','BDP','BDDP')"""
        ).fetchall()
        self.assertEqual(selected_matches, [])
        categories = {
            r["source_title"]
            for r in self.conn.execute(
                """SELECT source_title FROM prospect_evidence
                   WHERE candidate_id='PRO-CROSS' AND evidence_type='category_opportunity'"""
            )
        }
        self.assertEqual(categories, {"Antioxidant"})
        self.assertGreaterEqual(result["funnel_stats"]["existing_prospect_proactive_enriched"], 1)

    def test_cross_category_evidence_can_match_a_different_selected_category_than_query(self):
        import json
        run = RUN.create_run(
            self.conn, product_codes=["AO-168", "BDP"], country="South Korea"
        )
        queries = [{
            "product_code": "AO-168", "country": "South Korea",
            "query": "phosphite antioxidant distributor company South Korea",
            "query_type": "generic_distributor",
        }]
        self.conn.execute(
            "UPDATE discovery_runs SET queries_json=? WHERE id=?",
            (json.dumps(queries), run["id"]),
        )
        self.conn.commit()

        def searcher(query, limit=12):
            return [{
                "title": "Korea Engineering Compounds",
                "url": "https://engineering-compounds.co.kr/",
                "description": "South Korea engineering plastics compounder for PC ABS.",
                "provider": "test",
            }]

        def researcher(website, products):
            text = "South Korea engineering plastics compounder producing PC ABS compounds."
            return {
                "pages": [{"url": website, "page_type": "homepage", "text": text, "links": []}],
                "matches": [
                    {"product_code": "AO-168", "match_type": "weak", "match_score": 5,
                     "reason": "plastics", "evidence_count": 1, "evidence": []},
                    {"product_code": "BDP", "match_type": "medium", "match_score": 20,
                     "reason": "engineering plastics compounder", "evidence_count": 1, "evidence": []},
                ],
                "company_type": "compounder", "emails": [], "phones": [],
                "linkedin_url": None, "combined_text": text,
            }

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 1)
        candidate = self.conn.execute(
            "SELECT id FROM prospect_candidates WHERE discovery_run_id=?", (run["id"],)
        ).fetchone()
        self.assertIsNotNone(candidate)
        self.assertEqual(
            self.conn.execute(
                """SELECT COUNT(*) FROM prospect_product_matches
                   WHERE candidate_id=? AND product_code IN ('AO-168','BDP')""",
                (candidate["id"],),
            ).fetchone()[0],
            0,
        )
        categories = {
            r["source_title"]
            for r in self.conn.execute(
                """SELECT source_title FROM prospect_evidence
                   WHERE candidate_id=? AND evidence_type='category_opportunity'""",
                (candidate["id"],),
            )
        }
        self.assertEqual(categories, {"Flame Retardant"})

    def test_cross_category_exact_bdp_does_not_promote_bddp_buyer_clue_to_product_match(self):
        import json
        run = RUN.create_run(self.conn, product_codes=["BDP", "BDDP"], country="South Korea")
        queries = [{
            "product_code": "BDP", "country": "South Korea",
            "query": "BDP flame retardant supplier company South Korea", "query_type": "exact",
        }]
        self.conn.execute(
            "UPDATE discovery_runs SET queries_json=? WHERE id=?",
            (json.dumps(queries), run["id"]),
        )
        self.conn.commit()

        def searcher(query, limit=12):
            return [{
                "title": "Jinhae Engineering Plastics Co., Ltd.",
                "url": "https://compounder.co.kr/products",
                "description": "South Korea engineering plastics compounder BDP flame retardant PC ABS",
                "provider": "test",
            }]

        def researcher(website, products):
            text = "Jinhae Engineering Plastics Co., Ltd. is a South Korea engineering plastics compounder using BDP flame retardant for PC ABS."
            return {
                "pages": [{"url": website, "page_type": "products", "text": text, "links": []}],
                "matches": [
                    {"product_code": "BDP", "match_type": "strong", "match_score": 40,
                     "reason": "exact BDP", "evidence_count": 1, "evidence": []},
                    {"product_code": "BDDP", "match_type": "medium", "match_score": 20,
                     "reason": "engineering plastics compounder", "evidence_count": 1, "evidence": []},
                ],
                "company_type": "compounder", "emails": [], "phones": [],
                "linkedin_url": None, "combined_text": text,
            }

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 1)
        candidate = self.conn.execute(
            "SELECT id FROM prospect_candidates WHERE discovery_run_id=?", (run["id"],)
        ).fetchone()
        matches = {
            r["product_code"]: dict(r)
            for r in self.conn.execute(
                "SELECT * FROM prospect_product_matches WHERE candidate_id=?", (candidate["id"],)
            )
        }
        self.assertIn("BDP", matches)
        self.assertEqual(matches["BDP"]["match_type"], "strong")
        self.assertNotIn("BDDP", matches)

    def test_existing_fully_matched_nonbuyer_is_rejected_before_already_matched_shortcut(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,country,target_country,website,domain,
                 company_type,buyer_fit,country_validation_status,review_priority,
                 discovery_status,total_score,description,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "PRO-SERVICE", "Korea Market Entry Advisors", "korea market entry advisors",
                "South Korea", "South Korea", "https://market-entry.co.kr/", "market-entry.co.kr",
                "distributor", "distributor_buyer", "confirmed", 40,
                "discovered", 30,
                "Strategy consulting market research market entry business setup partners finding "
                "finding suppliers technology scouting trade missions meetings support importer of record "
                "representation and liaison local representation.",
                now, now,
            ),
        )
        self.conn.execute(
            """INSERT INTO prospect_product_matches(
                 id,candidate_id,product_code,match_type,match_score,reason,evidence_count,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            ("PMT-SERVICE-AO", "PRO-SERVICE", "AO-1010", "medium", 20, "prior false match", 1, now, now),
        )
        self.conn.commit()
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="South Korea")
        RUN.execute_run(self.conn, run["id"], searcher=lambda q, limit=12: [])
        row = dict(self.conn.execute("SELECT discovery_status,hold_reason FROM prospect_candidates WHERE id='PRO-SERVICE'").fetchone())
        self.assertEqual(row["discovery_status"], "rejected")
        self.assertIn("咨询", row["hold_reason"])

    def test_existing_crm_customer_is_not_recreated_as_prospect(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,norm_name,domain,created_at,updated_at)
               VALUES(?,?,?,?,?,?)""",
            ("CUS-EXIST", "Existing Chemical", "existing chemical", "existing.example", now, now),
        )
        self.conn.commit()
        run = RUN.create_run(self.conn, product_codes=["DBDPE"], country="UAE")

        def searcher(query, limit=6):
            return [{
                "title": "Existing Chemical",
                "url": "https://existing.example/products",
                "description": "DBDPE",
                "provider": "test",
            }]

        result = RUN.execute_run(
            self.conn, run["id"], searcher=searcher,
            researcher=lambda website, products: {"pages": [], "matches": []},
        )
        self.assertEqual(result["new_candidates"], 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM prospect_candidates").fetchone()[0], 0
        )

    def test_homepage_company_name_replaces_generic_search_title_before_final_dedup(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,norm_name,domain,created_at,updated_at)
               VALUES(?,?,?,?,?,?)""",
            ("CUS-RCHEM", "R Chemine Products Private Limited", "r chemine products", None, now, now),
        )
        self.conn.commit()
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="India")

        def searcher(query, limit=6):
            return [{
                "title": "Antioxidant",
                "url": "https://rchemine.in/antioxidant.html",
                "description": "Antioxidant 1010 polymer additives manufacturer",
                "provider": "test",
            }]

        def researcher(website, products):
            return {
                "pages": [{
                    "url": "https://rchemine.in/",
                    "page_type": "homepage",
                    "text": "R Chemine Products Pvt. Ltd. - Manufacturer of Functional Additives from Vadodara",
                    "links": [],
                }],
                "matches": [{
                    "product_code": "AO-1010", "match_type": "strong", "match_score": 40,
                    "reason": "exact AO-1010", "evidence_count": 1, "evidence": [],
                }],
                "company_type": "manufacturer", "emails": [], "phones": [],
                "linkedin_url": None,
                "combined_text": "R Chemine Products Pvt. Ltd. Antioxidant 1010 polymer additives manufacturer",
            }

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prospect_candidates").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 1)

    def test_domain_brand_in_homepage_replaces_seo_search_title(self):
        research = {
            "pages": [{
                "url": "https://sumiranmasterbatch.com/", "page_type": "homepage",
                "text": "Plastic Masterbatch Manufacturers Supplier Call Us Welcome to Sumiran Masterbatch Pvt. Ltd. Sumiran Masterbatch Pvt Ltd is a prominent masterbatch manufacturer.",
                "links": [],
            }]
        }
        name = RUN._company_name_from_research(
            "Plastic Masterbatch Manufacturers & Supplier in Ahmedabad Call Us",
            "sumiranmasterbatch.com", research,
        )
        self.assertEqual(name, "Sumiran Masterbatch Pvt. Ltd.")

    def test_navigation_prefix_in_official_self_identification_is_not_company_name(self):
        text = ("Home | Eram Chemical Skip to Content Home About Us Products "
                "Blog Contact us EBS Sign in Contact Us About Us ERAMCHEM PETROKIMYA "
                "is a supplier chemical products for petrochemical and plastic industries "
                "in Turkey. Established in 2010, EramChem Petrokimya has expanded its activities.")
        research={"pages":[{"page_type":"homepage","text":text}]}
        polluted="Contact Us About Us ERAMCHEM PETROKIMYA"
        self.assertEqual(RUN._explicit_company_name_from_text(text),"EramChem Petrokimya")
        self.assertEqual(RUN._company_name_from_research("Eram Chemical","eramchemical.com",research),
                         "EramChem Petrokimya")
        self.assertTrue(RUN.IDENTITY_RISK.needs_repair(polluted,"eramchemical.com"))
        self.assertEqual(RUN._final_candidate_company_name(polluted,"eramchemical.com",research),
                         "EramChem Petrokimya")
        self.assertIsNone(RUN._final_candidate_company_name(polluted,"eramchemical.com",{"pages":[]}))
        self.assertFalse(RUN.IDENTITY_RISK.needs_repair("Home Polymer Industries Ltd","homepolymer.example"))
        self.assertEqual(RUN.PDS.strip_company_navigation_prefix("About Us Contact Us Acme Polymer Ltd"),
                         "Acme Polymer Ltd")
        self.assertTrue(RUN.PDS.company_identity_quality("Our Products Filler Masterbatch","alexpolymer.com")["suspicious"])

    def test_cached_navigation_repair_requires_corroboration_and_preserves_state(self):
        c=self.conn
        name="Materials Reprocessed Materials Contact Us SYNTHPOLY Pty Ltd"
        c.execute("""INSERT INTO prospect_candidates(id,company_name,normalized_name,domain,
            website,discovery_status) VALUES('PRO-SYN',?,?,'synthpoly.example',
            'https://synthpoly.example/','on_hold')""",(name,PDS.norm_name(name)))
        c.execute("""INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,
            source_title,raw_text) VALUES('PEV-SYN-1','PRO-SYN','website_page',
            'https://synthpoly.example/','homepage',?)""",(name+" is an Australian polymer business.",))
        self.assertEqual(RUN.repair_cached_navigation_names(c)["count"],0)
        c.execute("""INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,
            source_title,raw_text) VALUES('PEV-SYN-2','PRO-SYN','web_search_result',
            'https://synthpoly.example/','Synthetic polymers',?)""",
            (json.dumps({"description":"SYNTHPOLY Pty Ltd is an Australian polymer business."}),))
        self.assertEqual(RUN.repair_cached_navigation_names(c)["count"],1)
        row=c.execute("SELECT company_name,normalized_name,discovery_status FROM prospect_candidates WHERE id='PRO-SYN'").fetchone()
        self.assertEqual(tuple(row),("SYNTHPOLY Pty Ltd","synthpoly","on_hold"))
        self.assertEqual(RUN.repair_cached_navigation_names(c)["count"],0)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM change_log WHERE entity_id='PRO-SYN'").fetchone()[0],2)

    def test_title_brand_repair_with_country_suffix_and_no_cached_echo(self):
        c=self.conn
        cases=(
            ("PRO-SYN-A","FictChem Bangladesh | Committed Towards You ACTIVITIES",
             "FictChem Bangladesh","fictchembd.example"," | Committed Towards You ACTIVITIES"),
            ("PRO-SYN-B","experience in the Polymers and Chemicals stretches back ...",
             "Fict Polymers","fictpolymersbd.example"," - experience in the Polymers and Chemicals stretches back ..."),
        )
        for cid,bad,name,host,suffix in cases:
            home=name+suffix+" Our company supplies polymers."
            research={"pages":[{"page_type":"homepage","text":home}]}
            self.assertTrue(RUN.IDENTITY_RISK.needs_repair(bad,host))
            self.assertEqual(RUN._company_name_from_result(name+suffix,host),name)
            self.assertEqual(RUN._company_name_from_research(bad,host,research),name)
            self.assertEqual(RUN._final_candidate_company_name(bad,host,research),name)
            self.assertIsNone(RUN._final_candidate_company_name(bad,host,{"pages":[]}))
            url="https://"+host+"/"
            c.execute("""INSERT INTO prospect_candidates(id,company_name,normalized_name,domain,
              website,discovery_status) VALUES(?,?,?,?,?,'discovered')""",(cid,bad,PDS.norm_name(bad),host,url))
            c.execute("""INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,
              source_title,raw_text) VALUES(?,?,'website_page',?,'homepage',?)""",(cid+"-H",cid,url,home))
            c.execute("""INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,
              source_title,raw_text) VALUES(?,?,'web_search_result',?,?,?)""",
              (cid+"-C",cid,url,name+suffix,json.dumps({"provider":"existing_prospect_cached_scan"})))
            self.assertEqual(RUN.repair_cached_navigation_names(c)["count"],0)
            c.execute("""INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,
              source_title,raw_text) VALUES(?,?,'web_search_result',?,?,?)""",
              (cid+"-S",cid,url,name+suffix,json.dumps({"provider":"synthetic_search"})))
            self.assertEqual(RUN.repair_cached_navigation_names(c)["count"],1)
            self.assertEqual(c.execute("SELECT company_name FROM prospect_candidates WHERE id=?",(cid,)).fetchone()[0],name)
        self.assertIsNone(RUN._observed_homepage_title_brand("Unrelated Company | Products","fictpolymersbd.example"))

    def test_blaplas_embedded_menu_boundary(self):
        polluted = "Materials Reprocessed Materials Contact Us BLAPLAS Pty Ltd"
        text = ("Blaplas, Manufactured Polymer Compounds & Traded Polymer Distributor "
                "Home About Us Markets " + polluted + " is an Australian Privately owned business.")
        research = {"pages":[{"page_type":"homepage","text":text}]}
        self.assertTrue(RUN.IDENTITY_RISK.needs_repair(polluted,"blaplas.com.au"))
        self.assertEqual(RUN._explicit_company_name_from_text(text),"BLAPLAS Pty Ltd")
        self.assertEqual(RUN._company_name_from_research(polluted,"blaplas.com.au",research),"BLAPLAS Pty Ltd")
        self.assertEqual(RUN._final_candidate_company_name(polluted,"blaplas.com.au",research),"BLAPLAS Pty Ltd")
        self.assertIsNone(RUN._final_candidate_company_name(polluted,"blaplas.com.au",{"pages":[]}))
        self.assertFalse(RUN.IDENTITY_RISK.needs_repair("Home Polymer Industries Ltd","homepolymer.example"))

    def test_explicit_homepage_identity_replaces_generic_titles(self):
        kimia = RUN._company_name_from_research(
            "kimia", "kimia.ae",
            {"pages": [{"page_type": "homepage", "text": "ABOUT kimia chemical trading Welcome to Kimia Chemical Trading Co, where innovation meets excellence."}]},
        )
        self.assertEqual(kimia, "Kimia Chemical Trading Co")
        gei = RUN._company_name_from_research(
            "Cable & Wire Compound Manufacturer in India", "gei.company",
            {"pages": [{"page_type": "homepage", "text": "About Us Wire & Cable Industry Manufacturer & Supplier Gladwin Electrolink Industries is a leading PVC compound manufacturer in India."}]},
        )
        self.assertEqual(gei, "Gladwin Electrolink Industries")
        varma = RUN._company_name_from_research(
            "Home", "varmachemicals.com",
            {"pages": [{"page_type": "homepage", "text": "WELCOME TO VARMA CHEMICALS Partnering Innovation with Chemistry At Varma Chemicals, we transform chemical manufacturing."}]},
        )
        self.assertEqual(varma, "Varma Chemicals")
        a1 = RUN._company_name_from_research(
            "Flame Retardant Manufacturers, Suppliers in India", "a1impex.com",
            {"pages": [{"page_type": "homepage", "text": "About A1 Impex 15+ YEARS OF EXPERIENCE IN POLYMERS A1 Impex is a global supplier of virgin polymers."}]},
        )
        self.assertEqual(a1, "A1 Impex")
        alsaif = RUN._company_name_from_research(
            "Al Saif Plastics", "alsaifplastics.com",
            {"pages": [{"page_type": "homepage", "text": "AL SAIF PLASTICS Al Saif Plastic Ind. Factory LLC is an ISO certified company."}]},
        )
        self.assertEqual(alsaif, "Al Saif Plastic Ind. Factory LLC")

    def test_generic_seo_title_without_brand_proof_cannot_invent_domain_brand(self):
        name = RUN._company_name_from_research(
            "Flame Retardant Manufacturers, Suppliers in India", "a1impex.com",
            {"pages": [{"page_type": "homepage", "text": "Products and industry information only."}]},
        )
        self.assertEqual(name, "Flame Retardant Manufacturers, Suppliers in India")
        self.assertIsNone(RUN._final_candidate_company_name(
            name,"a1impex.com",
            {"pages":[{"page_type":"homepage",
                       "text":"Products and industry information only."}]},
        ))

    def test_mixed_peer_buyer_is_kept_and_persisted(self):
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="India")

        def searcher(query, limit=6):
            return [{"title":"Mixed Polymer Pvt Ltd","url":"https://mixed.in/products","description":"masterbatch compounds additives manufacturer India","provider":"test"}]

        def researcher(website, products):
            return {
                "pages": [], "company_type":"masterbatch", "emails":["sales@mixed.in"], "phones":["+91 9999999999"],
                "linkedin_url":None,
                "combined_text":"India manufacturer of premium masterbatches compounds additives and fillers additives manufacturer",
                "matches":[{"product_code":"AO-1010","match_type":"strong","match_score":40,"reason":"exact","evidence_count":1,"evidence":[]}],
            }

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 1)
        row = dict(self.conn.execute("SELECT * FROM prospect_candidates").fetchone())
        self.assertEqual(row["buyer_fit"], "mixed_peer_buyer")
        self.assertIn("同行", row["buyer_fit_reason"])

    def test_india_flame_retardant_buyer_strategy_quality_fixture(self):
        run = RUN.create_run(
            self.conn,
            product_codes=["BDP", "DBDPE", "BDDP", "FR-245", "BPS"],
            country="India",
        )
        strategy_queries = [q for q in run["queries"] if q.get("query_type") == "buyer_strategy"]
        self.assertTrue(any("engineering plastics" in q["query"] for q in strategy_queries))
        self.assertTrue(any("cable compound" in q["query"] for q in strategy_queries))

        fixtures = {
            "buyer-cable.example": {
                "title": "India Cable Compounds Pvt Ltd",
                "description": "PVC and polyolefin cable compound manufacturer using flame retardant additives India",
                "text": "India cable compound manufacturer producing PVC and polyolefin cable compounds for wire and cable applications with polymer additives.",
                "company_type": "compounder",
            },
            "buyer-distributor.example": {
                "title": "India Polymer Trading LLP",
                "description": "Distributor of flame retardants and polymer additives India",
                "text": "India distributor and importer of flame retardants and polymer additives for engineering plastics and cable customers.",
                "company_type": "distributor",
            },
            "peer-fr.example": {
                "title": "India Flame Retardants Ltd",
                "description": "DBDPE flame retardant manufacturer and supplier India",
                "text": "India flame retardant manufacturer and additives manufacturer. We manufacture DBDPE and supply flame retardant additives.",
                "company_type": "manufacturer",
            },
            "noise-consulting.example": {
                "title": "India Polymer Market Consulting",
                "description": "Market research and consulting for polymer and flame retardant markets India",
                "text": "India market research consulting, strategy advisory and supplier scouting for chemicals and polymers.",
                "company_type": "service",
            },
        }
        served = set()

        def searcher(query, limit=12):
            # Feed the representative market only through the new buyer-strategy lane.
            if not any(q["query"] == query for q in strategy_queries):
                return []
            rows = []
            for domain, item in fixtures.items():
                if domain in served:
                    continue
                served.add(domain)
                rows.append({
                    "title": item["title"],
                    "url": "https://" + domain + "/",
                    "description": item["description"],
                    "provider": "test",
                })
            return rows

        def researcher(website, products):
            domain = website.split("//", 1)[-1].split("/", 1)[0]
            item = fixtures[domain]
            matches = []
            if domain == "peer-fr.example":
                matches = [{
                    "product_code": "DBDPE", "match_type": "strong", "match_score": 40,
                    "reason": "exact DBDPE", "evidence_count": 1, "evidence": [],
                }]
            return {
                "pages": [{"url": website, "page_type": "homepage", "text": item["text"], "links": []}],
                "matches": matches,
                "company_type": item["company_type"],
                "emails": ["info@" + domain],
                "phones": [], "linkedin_url": None,
                "combined_text": item["text"],
            }

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        rows = [dict(r) for r in self.conn.execute(
            "SELECT domain,buyer_fit,review_priority FROM prospect_candidates WHERE discovery_run_id=?",
            (run["id"],),
        ).fetchall()]
        by_domain = {r["domain"]: r for r in rows}

        self.assertIn("buyer-cable.example", by_domain)
        self.assertIn(by_domain["buyer-cable.example"]["buyer_fit"], ("target_buyer", "mixed_peer_buyer"))
        self.assertIn("buyer-distributor.example", by_domain)
        self.assertEqual(by_domain["buyer-distributor.example"]["buyer_fit"], "distributor_buyer")
        self.assertNotIn("peer-fr.example", by_domain)
        self.assertNotIn("noise-consulting.example", by_domain)
        self.assertGreaterEqual(result["funnel_stats"]["supplier_peer"], 1)
        buyer_priorities = [
            by_domain["buyer-cable.example"]["review_priority"],
            by_domain["buyer-distributor.example"]["review_priority"],
        ]
        self.assertTrue(all(p > 0 for p in buyer_priorities))

    def test_same_product_additive_manufacturer_is_not_admitted_as_buyer(self):
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="India")

        def searcher(query, limit=6):
            return [{
                "title": "Beta Antioxidants Pvt Ltd",
                "url": "https://beta-additives.example/ao-1010",
                "description": "Antioxidant 1010 manufacturer and polymer additives supplier",
                "provider": "test",
            }]

        def researcher(website, products):
            return {
                "pages": [{
                    "url": "https://beta-additives.example/",
                    "page_type": "homepage",
                    "text": "Beta Antioxidants Pvt Ltd - antioxidant manufacturer and additives manufacturer. Our antioxidants include AO-1010.",
                    "links": [],
                }],
                "matches": [{
                    "product_code": "AO-1010", "match_type": "strong", "match_score": 40,
                    "reason": "exact AO-1010", "evidence_count": 1, "evidence": [],
                }],
                "company_type": "manufacturer", "emails": ["sales@beta-additives.example"],
                "phones": [], "linkedin_url": None,
                "combined_text": "Beta Antioxidants Pvt Ltd antioxidant manufacturer additives manufacturer our antioxidants AO-1010",
            }

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prospect_candidates").fetchone()[0], 0)
        self.assertEqual(
            sum(x["supplier_peer_filtered"] for x in result["intent_stats"].values()), 1
        )
        self.assertEqual(result["funnel_stats"]["supplier_peer"], 1)

    def test_korean_marketplaces_are_excluded_before_research(self):
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="South Korea")

        def searcher(query, limit=12):
            return [{
                "title": "Antioxidant 1010 Korean Seller",
                "url": "https://www.tradekorea.com/product/detail/P475456/",
                "description": "antioxidant 1010 supplier South Korea",
                "provider": "test",
            }]

        def researcher(website, products):
            raise AssertionError("marketplace host must be blocked before website research")

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 0)
        self.assertGreater(result["funnel_stats"]["excluded_host"], 0)

    def test_market_entry_consultancy_is_filtered_as_nonbuyer_service(self):
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="South Korea")

        def searcher(query, limit=12):
            return [{
                "title": "Korea Polymer Sourcing Partner",
                "url": "https://consulting-example.co.kr/",
                "description": "South Korea chemical supplier sourcing company",
                "provider": "test",
            }]

        def researcher(website, products):
            text = (
                "South Korea strategy consulting market research market entry business setup "
                "partners finding sourcing suppliers technology scouting trade missions meetings support "
                "importer of record representation and liaison local representation."
            )
            return {
                "pages": [{"url": website, "page_type": "homepage", "text": text, "links": []}],
                "matches": [{"product_code": "AO-1010", "match_type": "medium", "match_score": 20,
                             "reason": "buyer type clue", "evidence_count": 1, "evidence": []}],
                "company_type": "distributor", "emails": ["info@consulting-example.co.kr"],
                "phones": [], "linkedin_url": None, "combined_text": text,
            }

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 0)
        self.assertGreater(result["funnel_stats"]["nonbuyer_service"], 0)

    def test_directory_portal_is_filtered_after_website_research(self):
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="India")

        def searcher(query, limit=6):
            return [{
                "title": "Chemical Business Directory",
                "url": "https://chemicalbusinessdirectory.example/companies/nichem",
                "description": "Polymer additives distributor and antioxidant supplier India",
                "provider": "test",
            }]

        def researcher(website, products):
            text = (
                "Chemical Business Directory Directory All Companies Companies by Countries "
                "Companies by Cities Companies by Business Activities Add / Update Your Company "
                "Post Buyer Requirements View Company Data India polymer additives distributor antioxidant 1010"
            )
            return {
                "pages": [{"url": website, "page_type": "homepage", "text": text, "links": []}],
                "matches": [{"product_code": "AO-1010", "match_type": "strong", "match_score": 40, "reason": "exact", "evidence_count": 1, "evidence": []}],
                "company_type": "distributor", "emails": ["info@chemicalbusinessdirectory.example"],
                "phones": ["+91 9876543210"], "linkedin_url": None, "combined_text": text,
            }

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prospect_candidates").fetchone()[0], 0)
        self.assertEqual(result["funnel_stats"]["directory_or_portal"], 1)

    def test_hard_excluded_country_is_filtered_even_when_target_country_is_confirmed(self):
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="UAE")

        def searcher(query, limit=6):
            return [{
                "title": "Gulf Polymer Trading LLC",
                "url": "https://gulfpolymer.example.ru/products",
                "description": "Polymer additives distributor antioxidant 1010 UAE",
                "provider": "test",
            }]

        def researcher(website, products):
            return {
                "pages": [{"url": website, "page_type": "homepage", "text": "Dubai UAE polymer additives distributor antioxidant 1010", "links": []}],
                "matches": [{"product_code": "AO-1010", "match_type": "strong", "match_score": 40, "reason": "exact", "evidence_count": 1, "evidence": []}],
                "company_type": "distributor", "emails": ["sales@gulfpolymer.example.ru"],
                "phones": ["+971 4 1234567"], "linkedin_url": None,
                "combined_text": "Dubai UAE polymer additives distributor antioxidant 1010",
            }

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prospect_candidates").fetchone()[0], 0)
        self.assertEqual(result["funnel_stats"]["excluded_country"], 1)

    def test_country_mismatch_is_filtered_before_candidate_write(self):
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="India")

        def searcher(query, limit=6):
            return [{
                "title": "China Additives Co Ltd",
                "url": "https://china-additives.example/ao-1010",
                "description": "Polymer additives distributor antioxidant 1010",
                "provider": "test",
            }]

        def researcher(website, products):
            return {
                "pages": [{"url": website, "page_type": "homepage", "text": "China polymer additives distributor", "links": []}],
                "matches": [{"product_code": "AO-1010", "match_type": "strong", "match_score": 40, "reason": "exact", "evidence_count": 1, "evidence": []}],
                "company_type": "distributor", "emails": ["sales@china-additives.example"],
                "phones": ["+86 532 1234567"], "linkedin_url": None,
                "combined_text": "China polymer additives distributor antioxidant 1010",
            }

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prospect_candidates").fetchone()[0], 0)
        self.assertEqual(sum(x["country_mismatch_filtered"] for x in result["intent_stats"].values()), 1)
        self.assertEqual(result["funnel_stats"]["country_mismatch"], 1)

    def test_country_unknown_keeps_target_country_separate_from_actual_country(self):
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="India")

        def searcher(query, limit=6):
            return [{
                "title": "Gamma Polymer Additives",
                "url": "https://gamma.example/products",
                "description": "Polymer additives distributor antioxidant 1010",
                "provider": "test",
            }]

        def researcher(website, products):
            return {
                "pages": [{"url": website, "page_type": "homepage", "text": "Gamma Polymer Additives distributor", "links": []}],
                "matches": [{"product_code": "AO-1010", "match_type": "strong", "match_score": 40, "reason": "exact", "evidence_count": 1, "evidence": []}],
                "company_type": "distributor", "emails": ["sales@gamma.example"],
                "phones": [], "linkedin_url": None,
                "combined_text": "Gamma Polymer Additives distributor antioxidant 1010",
            }

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        self.assertEqual(result["new_candidates"], 1)
        c = dict(self.conn.execute("SELECT * FROM prospect_candidates").fetchone())
        self.assertEqual(c["target_country"], "India")
        self.assertIsNone(c["country"])
        self.assertEqual(c["country_validation_status"], "unknown")

    def test_run_funnel_tracks_mixed_rejection_reasons(self):
        import json
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,norm_name,domain,created_at,updated_at)
               VALUES(?,?,?,?,?,?)""",
            ("CUS-FUNNEL", "Existing Funnel", "existing funnel", "existing.example", now, now),
        )
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="India")
        one_query = [{
            "product_code": "AO-1010", "country": "India",
            "query": '"hindered phenolic antioxidant" supplier India',
            "query_type": "generic_supplier",
        }]
        self.conn.execute(
            "UPDATE discovery_runs SET queries_json=? WHERE id=?",
            (json.dumps(one_query), run["id"]),
        )
        self.conn.commit()

        def searcher(query, limit=12):
            return [
                {"title":"Marketplace","url":"https://tradeindia.com/x","description":"polymer additives supplier"},
                {"title":"What is antioxidant?","url":"https://article.example/x","description":"definition and examples"},
                {"title":"Existing Funnel","url":"https://existing.example/products","description":"polymer additives distributor"},
                {"title":"Fetch Fail Chemicals","url":"https://fetchfail.example/products","description":"polymer additives distributor"},
                {"title":"China Additives","url":"https://china-funnel.example/products","description":"polymer additives distributor"},
                {"title":"Alpha India Pvt Ltd","url":"https://alpha-funnel.in/products","description":"polymer additives distributor"},
            ]

        def researcher(website, products):
            if "fetchfail" in website:
                raise RuntimeError("fetch failed")
            if "china-funnel" in website:
                return {
                    "pages": [], "company_type":"distributor", "emails":[], "phones":["+86 21 12345678"],
                    "linkedin_url":None, "combined_text":"China polymer additives distributor antioxidant 1010",
                    "matches":[{"product_code":"AO-1010","match_type":"strong","match_score":40,"reason":"exact","evidence_count":1,"evidence":[]}],
                }
            return {
                "pages": [], "company_type":"distributor", "emails":["sales@alpha-funnel.in"], "phones":["+91 9876543210"],
                "linkedin_url":None, "combined_text":"India polymer additives distributor antioxidant 1010",
                "matches":[{"product_code":"AO-1010","match_type":"strong","match_score":40,"reason":"exact","evidence_count":1,"evidence":[]}],
            }

        result = RUN.execute_run(self.conn, run["id"], searcher=searcher, researcher=researcher)
        f = result["funnel_stats"]
        self.assertEqual(f["search_result"], 6)
        self.assertEqual(f["excluded_host"], 1)
        self.assertEqual(f["noncommercial_result"], 1)
        self.assertEqual(f["existing_prospect_or_crm"], 1)
        self.assertEqual(f["website_fetch_failed"], 1)
        self.assertEqual(f["country_mismatch"], 1)
        self.assertEqual(f["candidate_created"], 1)
        self.assertEqual(f["qualified_created"], 1)
        saved = json.loads(self.conn.execute(
            "SELECT funnel_stats_json FROM discovery_runs WHERE id=?", (run["id"],)
        ).fetchone()[0])
        self.assertEqual(saved, f)

    def test_run_batch_checkpoints_and_resumes_without_resetting_stats(self):
        import json
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="India")
        queries = [
            {"product_code":"AO-1010","country":"India","query":f"query {i} company India","query_type":"exact"}
            for i in range(3)
        ]
        self.conn.execute(
            "UPDATE discovery_runs SET queries_json=? WHERE id=?",
            (json.dumps(queries), run["id"]),
        )
        self.conn.commit()

        calls = []
        def searcher(query, limit=12):
            calls.append(query)
            return [{"title":"What is antioxidant?","url":f"https://article{len(calls)}.example/x","description":"definition guide"}]

        first = RUN.execute_run_batch(self.conn, run["id"], searcher=searcher, researcher=lambda *_: {}, max_queries=1)
        self.assertEqual(first["status"], "running")
        self.assertEqual(first["progress"]["next_query_index"], 1)
        self.assertEqual(first["funnel_stats"]["search_result"], 1)

        second = RUN.execute_run_batch(self.conn, run["id"], searcher=searcher, researcher=lambda *_: {}, max_queries=1)
        self.assertEqual(second["status"], "running")
        self.assertEqual(second["progress"]["next_query_index"], 2)
        self.assertEqual(second["funnel_stats"]["search_result"], 2)

        third = RUN.execute_run_batch(self.conn, run["id"], searcher=searcher, researcher=lambda *_: {}, max_queries=1)
        self.assertEqual(third["status"], "completed")
        self.assertEqual(third["progress"]["next_query_index"], 3)
        self.assertTrue(third["progress"]["done"])
        self.assertEqual(third["funnel_stats"]["search_result"], 3)
        saved = dict(self.conn.execute("SELECT * FROM discovery_runs WHERE id=?", (run["id"],)).fetchone())
        self.assertEqual(json.loads(saved["progress_json"])["next_query_index"], 3)

    def test_run_reconciles_persisted_candidates_after_stale_counter(self):
        import json
        run=RUN.create_run(self.conn,product_codes=["AO-1010"],country="India")
        q=[{"product_code":"AO-1010","country":"India","query":"noop company India","query_type":"exact"}]
        self.conn.execute("UPDATE discovery_runs SET queries_json=?,new_candidates=0,qualified_candidates=0 WHERE id=?",(json.dumps(q),run["id"]))
        now=db.now_str()
        self.conn.execute("""INSERT INTO prospect_candidates(id,discovery_run_id,company_name,normalized_name,total_score,discovery_status,created_at,updated_at)
                          VALUES('PRO-RACE',?,'Race Recovery Co','race recovery co',70,'discovered',?,?)""",(run["id"],now,now))
        self.conn.commit()
        result=RUN.execute_run_batch(self.conn,run["id"],searcher=lambda *_:[],researcher=lambda *_:{})
        self.assertEqual(result["new_candidates"],1);self.assertEqual(result["qualified_candidates"],1)
        self.assertEqual(result["funnel_stats"]["candidate_created"],1);self.assertEqual(result["funnel_stats"]["qualified_created"],1)
        saved=dict(self.conn.execute("SELECT new_candidates,qualified_candidates,funnel_stats_json FROM discovery_runs WHERE id=?",(run["id"],)).fetchone())
        self.assertEqual(saved["new_candidates"],1);self.assertEqual(saved["qualified_candidates"],1);self.assertEqual(json.loads(saved["funnel_stats_json"])["candidate_created"],1)

    def test_same_run_parallel_execution_is_rejected_by_advisory_lock(self):
        import fcntl
        run=RUN.create_run(self.conn,product_codes=["AO-1010"],country="India")
        path=RUN._run_lock_path(self.conn,run["id"])
        with open(path,"a+") as fh:
            fcntl.flock(fh.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError,"already executing"):
                RUN.execute_run_batch(self.conn,run["id"],searcher=lambda *_:[],researcher=lambda *_:{})
            fcntl.flock(fh.fileno(),fcntl.LOCK_UN)

    def test_spa04_worker_honors_runtime_source_result_cap(self):
        run = RUN.create_run(
            self.conn,
            product_codes=["AO-1010"],
            country="Vietnam",
            strategy_context={"source_pilot": {
                "enabled": True,
                "max_queries_total": 1,
                "source_result_cap": 2,
                "runtime_mode": "spa04_bounded_runtime",
            }},
        )
        original = RUN.PSPILOT.collect_enabled_source_results

        def fake_collect(conn, *, source_type, country, product_codes, stats, **kwargs):
            if source_type != "exhibition":
                return []
            return [
                {"title": f"Row {i}", "url": f"https://www.linkedin.com/company/test-{i}"}
                for i in range(4)
            ]

        RUN.PSPILOT.collect_enabled_source_results = fake_collect
        try:
            result = RUN.execute_run_batch(
                self.conn,
                run["id"],
                searcher=lambda *_args, **_kwargs: [],
                researcher=lambda *_args, **_kwargs: {},
                max_queries=1,
            )
        finally:
            RUN.PSPILOT.collect_enabled_source_results = original

        self.assertEqual(result["progress"]["source_pilot_runtime"]["source_result_cap"], 2)
        self.assertEqual(result["progress"]["source_pilot_runtime"]["runtime_mode"], "spa04_bounded_runtime")
        self.assertEqual(result["funnel_stats"]["search_result"], 2)

    def test_ds04_prefilter_rejects_before_expensive_website_research(self):
        run = RUN.create_run(
            self.conn,
            product_codes=["AO-1010"],
            country="Vietnam",
            strategy_context={"source_pilot": {"enabled": True, "max_queries_total": 1}},
        )
        research_calls = []
        original = RUN.PSPILOT.collect_enabled_source_results

        def fake_collect(conn, *, source_type, country, product_codes, stats, **kwargs):
            if source_type != "exhibition":
                return []
            source = {
                "id": "SRC-FOREIGN-MACHINE",
                "source_name": "Foreign Machine Expo Row",
                "source_type": "exhibition",
                "provider_type": "exhibition_directory",
                "country": "Vietnam",
            }
            RUN.PSPILOT.ensure_bucket(stats, source)
            return [{
                "title": "Website",
                "url": "https://foreign-machine.example/",
                "source_id": source["id"],
                "source_name": source["source_name"],
                "source_type": "exhibition_directory",
                "source_country_clue": "Germany",
                "source_context_text": "butt welding machines for wire and cable",
            }]

        RUN.PSPILOT.collect_enabled_source_results = fake_collect
        try:
            result = RUN.execute_run_batch(
                self.conn,
                run["id"],
                searcher=lambda *_args, **_kwargs: [],
                researcher=lambda website, products: research_calls.append(website) or {},
                max_queries=1,
            )
        finally:
            RUN.PSPILOT.collect_enabled_source_results = original

        self.assertEqual(research_calls, [])
        stats = result["progress"]["source_pilot_stats"]["SRC-FOREIGN-MACHINE"]
        self.assertEqual(stats["country_reject"], 1)
        self.assertEqual(stats["researched"], 0)
        self.assertEqual(stats["prefilter_pass"], 0)

    def test_ds04_research_stage_country_loss_is_source_attributed(self):
        run = RUN.create_run(
            self.conn,
            product_codes=["AO-1010"],
            country="Vietnam",
            strategy_context={"source_pilot": {"enabled": True, "max_queries_total": 1}},
        )
        original = RUN.PSPILOT.collect_enabled_source_results

        def fake_collect(conn, *, source_type, country, product_codes, stats, **kwargs):
            if source_type != "exhibition":
                return []
            source = {
                "id": "SRC-COUNTRY-RESEARCH",
                "source_name": "Country Research Source",
                "source_type": "exhibition",
                "provider_type": "exhibition_directory",
                "country": "Vietnam",
            }
            RUN.PSPILOT.ensure_bucket(stats, source)
            return [{
                "title": "Acme Materials",
                "url": "https://acme-materials.example/",
                "source_id": source["id"],
                "source_name": source["source_name"],
                "source_type": "exhibition_directory",
                "source_context_text": "polymer materials company",
            }]

        def researcher(website, products):
            return {
                "pages": [{"url": website, "page_type": "homepage",
                           "text": "Acme Materials headquartered in Germany", "links": []}],
                "errors": [],
                "company_type": "manufacturer",
                "emails": [],
                "phones": [],
                "linkedin_url": None,
                "combined_text": "Acme Materials headquartered in Germany",
                "matches": [],
            }

        RUN.PSPILOT.collect_enabled_source_results = fake_collect
        try:
            result = RUN.execute_run_batch(
                self.conn, run["id"],
                searcher=lambda *_args, **_kwargs: [],
                researcher=researcher,
                max_queries=1,
            )
        finally:
            RUN.PSPILOT.collect_enabled_source_results = original

        stats = result["progress"]["source_pilot_stats"]["SRC-COUNTRY-RESEARCH"]
        self.assertEqual(stats["prefilter_pass"], 1)
        self.assertEqual(stats["researched"], 1)
        self.assertEqual(stats["country_reject"], 1)
        self.assertEqual(stats["funnel_rejected"], 1)
        self.assertEqual(stats["candidate_created"], 0)

    def test_ds04_audited_source_buyer_icp_is_retained_without_product_claim(self):
        run = RUN.create_run(
            self.conn,
            product_codes=["AO-1010"],
            country="Vietnam",
            strategy_context={"source_pilot": {"enabled": True, "max_queries_total": 1}},
        )
        original = RUN.PSPILOT.collect_enabled_source_results

        def fake_collect(conn, *, source_type, country, product_codes, stats, **kwargs):
            if source_type != "exhibition":
                return []
            source = {
                "id": "SRC-VN-COMPOUNDER",
                "source_name": "Audited Vietnam Expo",
                "source_type": "exhibition",
                "provider_type": "exhibition_directory",
                "country": "Vietnam",
            }
            RUN.PSPILOT.ensure_bucket(stats, source)
            return [{
                "title": "Brightstar VN",
                "url": "https://brightstar.vn/",
                "source_id": source["id"],
                "source_name": source["source_name"],
                "source_type": "exhibition_directory",
                "source_country_clue": "Vietnam",
                "source_context_text": (
                    "Vietnam manufacturer of virgin PVC compound granules for electric cable, "
                    "door gasket, plugs and other plastic applications"
                ),
            }]

        def researcher(website, products):
            return {
                "pages": [{"url": website, "page_type": "homepage",
                           "text": "Brightstar VN Vietnam", "links": []}],
                "errors": [],
                "company_type": None,
                "emails": [],
                "phones": [],
                "linkedin_url": None,
                "combined_text": "Brightstar VN Vietnam",
                "matches": [],
            }

        RUN.PSPILOT.collect_enabled_source_results = fake_collect
        try:
            result = RUN.execute_run_batch(
                self.conn,
                run["id"],
                searcher=lambda *_args, **_kwargs: [],
                researcher=researcher,
                max_queries=1,
            )
        finally:
            RUN.PSPILOT.collect_enabled_source_results = original

        self.assertEqual(result["new_candidates"], 1)
        self.assertEqual(result["qualified_candidates"], 0)
        self.assertEqual(result["funnel_stats"]["source_buyer_icp_retained"], 1)
        source_stats = result["progress"]["source_pilot_stats"]["SRC-VN-COMPOUNDER"]
        self.assertEqual(source_stats["buyer_icp_pass"], 1)
        candidate = dict(self.conn.execute(
            "SELECT * FROM prospect_candidates WHERE discovery_run_id=?", (run["id"],)
        ).fetchone())
        self.assertEqual(candidate["buyer_fit"], "target_buyer")
        self.assertEqual(candidate["company_type"], "compounder")
        self.assertLess(candidate["total_score"], 60)
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM prospect_product_matches WHERE candidate_id=?", (candidate["id"],)
        ).fetchone())
        signal = dict(self.conn.execute(
            """SELECT source_title,raw_text FROM prospect_evidence
               WHERE candidate_id=? AND evidence_type='candidate_signal'""",
            (candidate["id"],),
        ).fetchone())
        self.assertEqual(signal["source_title"], "Audited Source Buyer ICP")
        self.assertIn("未把机会映射到任何具体牌号或类别", signal["raw_text"])

    def test_normal_discovery_does_not_use_ds04_source_buyer_override(self):
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="Vietnam")
        queries = [{
            "product_code": "AO-1010",
            "country": "Vietnam",
            "query": "PVC compound company Vietnam",
            "query_type": "buyer_strategy",
        }]
        self.conn.execute(
            "UPDATE discovery_runs SET queries_json=? WHERE id=?",
            (json.dumps(queries), run["id"]),
        )
        self.conn.commit()

        def searcher(query, limit=12):
            return [{
                "title": "Brightstar VN",
                "url": "https://brightstar-normal.example/",
                "description": "Vietnam PVC compound granules for electric cable applications",
                "provider": "test",
            }]

        def researcher(website, products):
            return {
                "pages": [{"url": website, "page_type": "homepage",
                           "text": "Vietnam manufacturer of virgin PVC compound granules for electric cable applications",
                           "links": []}],
                "errors": [],
                "company_type": "manufacturer",
                "emails": [],
                "phones": [],
                "linkedin_url": None,
                "combined_text": "Vietnam manufacturer of virgin PVC compound granules for electric cable applications",
                "matches": [],
            }

        result = RUN.execute_run_batch(
            self.conn, run["id"], searcher=searcher, researcher=researcher, max_queries=1,
        )
        self.assertEqual(result["new_candidates"], 0)
        self.assertEqual(result["funnel_stats"]["source_buyer_icp_retained"], 0)

    def test_v309_independent_sources_survive_web_or_other_adapter_failure(self):
        from unittest.mock import patch
        run=RUN.create_run(self.conn,product_codes=["AO-1010"],country="Vietnam",
            created_by="daily_acquisition",strategy_context={"source_pilot":{"enabled":True,"max_queries_total":1,"source_result_cap":2}})
        def failed(*args,**kwargs):raise RuntimeError("synthetic provider failure")
        def fake_assoc(*args,**kwargs):
            return [{"title":"Synthetic directory company","url":"https://linkedin.com/company/synthetic-v309",
                     "source_type":"association_directory","source_id":"SRC-SYN"}]
        with patch.object(RUN,"exhibition_results",side_effect=failed),patch.object(RUN,"association_results",side_effect=fake_assoc),patch.object(RUN,"public_directory_results",return_value=[]),patch.object(RUN,"trade_source_results",return_value=[]):
            out=RUN.execute_run_batch(self.conn,run["id"],searcher=failed,
                researcher=lambda *_:self.fail("excluded domain must not be researched"),max_queries=1)
        self.assertEqual(out["funnel_stats"]["search_result"],1)
        self.assertTrue(any("source exhibition" in x for x in out["errors"]))
        self.assertTrue(any(x["status"]=="failed" for x in out["progress"]["v3_query_outcomes"]))

    def test_search_failure_is_recorded_and_does_not_abort_run(self):
        run = RUN.create_run(self.conn, product_codes=["HALS-944"], country="India")

        def broken(query, limit=6):
            raise RuntimeError("search temporarily unavailable")

        result = RUN.execute_run(self.conn, run["id"], searcher=broken)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["errors"])
        saved = dict(self.conn.execute(
            "SELECT * FROM discovery_runs WHERE id=?", (run["id"],)
        ).fetchone())
        self.assertIn("search temporarily unavailable", saved["error"])


if __name__ == "__main__":
    unittest.main()
