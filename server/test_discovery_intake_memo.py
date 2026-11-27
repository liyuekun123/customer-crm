"""Only the CRM worker may develop prospects. These are synthetic offline tests."""
import json
import os
import tempfile
import unittest

import db
import prospect_discovery_run_service as RUN


class IntakeQualityAndRescanMemoTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path=os.path.join(temp.name,"isolated.db")
        self.conn=db.get_conn(path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        stamp=db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates(
               id,company_name,country,target_country,domain,website,
               company_type,buyer_fit,country_validation_status,discovery_status,
               created_at,updated_at)
               VALUES('PRO-MOCK','Rivergate Compounders','India','India',
               'rivergate.example','https://rivergate.example/',
               'masterbatch','target_buyer','confirmed','discovered',?,?)""",
            (stamp,stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('PEV-MOCK','PRO-MOCK','website_page',
               'https://rivergate.example/',
               'Rivergate Compounders builds packaging equipment and supplies custom services.',?)""",
            (stamp,),
        )
        self.conn.commit()

    def rescan(self,codes):
        products=[dict(r) for r in self.conn.execute(
            "SELECT * FROM discovery_products WHERE product_code IN ("+
            ",".join("?" for _ in codes)+")",codes,
        )]
        return RUN._proactively_enrich_existing_prospects(
            self.conn,run_id="DRN-SYN",country="India",
            products=products,
            evidence_gen=db.IdGen(self.conn,"prospect_evidence","PEV"),
            match_gen=db.IdGen(self.conn,"prospect_product_matches","PMT"),
            funnel_stats=RUN._new_funnel_stats(),
        )

    def test_unchanged_cached_evidence_is_not_rescanned_in_every_run(self):
        first=self.rescan(["AO-1010"])
        self.assertEqual(first["scanned"],1)
        self.assertEqual(first["no_match"],1)
        second=self.rescan(["AO-1010"])
        self.assertEqual(second["scanned"],0)
        self.assertEqual(second["cached_skipped"],1)
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM prospect_cached_rescan_memo"
            ).fetchone()[0],1,
        )
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM customers").fetchone()[0],0
        )
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0
        )

    def test_new_official_text_invalidates_cached_negative_result(self):
        self.rescan(["AO-1010"])
        self.conn.execute(
            "UPDATE prospect_evidence SET raw_text=raw_text||' Polymer additives and antioxidant masterbatch production.' WHERE id='PEV-MOCK'"
        )
        self.conn.commit()
        changed=self.rescan(["AO-1010"])
        self.assertEqual(changed["scanned"],1)
        self.assertEqual(changed["cached_skipped"],0)

    def test_new_product_scope_reopens_cached_review(self):
        self.rescan(["AO-1010"])
        alternate=self.rescan(["UV-531"])
        self.assertEqual(alternate["scanned"],1)
        self.assertEqual(alternate["cached_skipped"],0)
        again=self.rescan(["UV-531"])
        self.assertEqual(again["scanned"],0)
        self.assertEqual(again["cached_skipped"],1)

    def test_held_and_other_gate_changes_invalidate_memo(self):
        self.rescan(["AO-1010"])
        self.conn.execute(
            "UPDATE prospect_candidates SET discovery_status='on_hold' WHERE id='PRO-MOCK'"
        )
        self.conn.commit()
        second=self.rescan(["AO-1010"])
        self.assertEqual(second["scanned"],1)
        self.assertEqual(
            self.conn.execute(
                "SELECT discovery_status FROM prospect_candidates WHERE id='PRO-MOCK'"
            ).fetchone()[0],"on_hold"
        )

    def test_source_seo_override_does_not_replace_official_company(self):
        good=RUN._final_candidate_company_name(
            "Rivergate Compounders","rivergate.example",
            {"pages":[{"page_type":"homepage",
                       "text":"Rivergate Compounders is a supplier of plastic packaging equipment."}]},
            structured_source_name="Search News Contact Welcome Company Products"
        )
        self.assertEqual(good,"Rivergate Compounders")

    def test_unresolved_product_page_title_is_not_saved_as_company(self):
        result=RUN._final_candidate_company_name(
            "Masterbatch","masterbatch.example",
            {"pages":[{"page_type":"homepage",
                       "text":"Home Products Masterbatch Available Materials Contact Information"}]},
            structured_source_name="Masterbatch and additives products"
        )
        self.assertIsNone(result)

    def test_verified_domain_brand_can_resolve_nav_title(self):
        result=RUN._final_candidate_company_name(
            "Search News Contact Welcome VJCHEM Group JSC","vjchem.example",
            {"pages":[{"page_type":"homepage",
                       "text":"VJCHEM Group JSC manufactures and distributes specialty chemicals."}]},
        )
        self.assertEqual(result,"VJCHEM")

    def test_screenshot_seo_titles_require_homepage_company_identity(self):
        cases=[
            ("Distribuzione Materie Plastiche in Italia","arcoplexgroup.it",
             "Arcoplex Group is a solid and dynamic company.","Arcoplex Group"),
            ("Global Supplier Of Finished Products & Machined Components","samaterials.co.uk",
             "Stanford Advanced Materials is a highly experienced supplier.","Stanford Advanced Materials"),
            ("Masterbatch Manufacturer in Netherlands","perfectcolourants.com",
             "Perfect Colourants & Plastics Pvt.Ltd is a masterbatch manufacturer in India.",
             "Perfect Colourants & Plastics Pvt.Ltd"),
        ]
        for title,domain,homepage,expected in cases:
            with self.subTest(title=title):
                research={"pages":[{"page_type":"homepage","text":homepage}]}
                initial=RUN._company_name_from_result(title,domain)
                revised=RUN._company_name_from_research(initial,domain,research)
                self.assertEqual(
                    RUN._final_candidate_company_name(revised,domain,research),expected
                )
                self.assertIsNone(RUN._final_candidate_company_name(
                    initial,domain,{"pages":[{"page_type":"homepage",
                                              "text":"Home products catalog contact"}]}
                ))

    def test_about_us_is_not_company_when_official_identity_unresolved(self):
        domain="bestcolorant.com"
        initial=RUN._company_name_from_result("About Us",domain)
        self.assertIsNone(RUN._final_candidate_company_name(
            initial,domain,{"pages":[{"page_type":"homepage",
                                      "text":"About Us Products Masterbatch Contact"}]}
        ))


if __name__=="__main__":
    unittest.main()
