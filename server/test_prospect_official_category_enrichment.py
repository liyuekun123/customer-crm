"""Official product page conversion enrichment: does not release, promote or email."""
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import prospect_official_category_enrichment as E
import prospect_promotion_service as P
from test_prospect_category_production import ProductionCategoryTests


class OfficialCategorySupplyTests(unittest.TestCase):
    def setUp(self):
        ProductionCategoryTests.setUp(self)
        self.conn.execute(
            """UPDATE prospect_candidates SET domain='atlasmasterbatch.co.th',
               website='https://atlasmasterbatch.co.th',contact_research_attempts=2
               WHERE id='PRO-PROD'"""
        )
        self.conn.execute(
            """UPDATE prospect_contacts
               SET email='info@atlasmasterbatch.co.th',
                   source_url='https://atlasmasterbatch.co.th/contact'
               WHERE id='PEC-PROD'"""
        )
        self.conn.execute(
            """UPDATE prospect_evidence
               SET source_url='https://atlasmasterbatch.co.th/',
                   raw_text='Atlas Masterbatch Co Ltd manufactures polymer masterbatches and compounds in Thailand with long-term production experience, consistent processing service and material matching capability.'
               WHERE id='PEV-PROD'"""
        )
        self.conn.commit()
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path=os.path.join(d.name,"crm.db")
        disk=sqlite3.connect(self.path)
        self.conn.backup(disk);disk.close()
        def connect():
            c=sqlite3.connect(self.path,timeout=10)
            c.row_factory=sqlite3.Row
            return c
        self.connect=connect
        mock=patch.object(E,"get_conn",side_effect=connect)
        mock.start();self.addCleanup(mock.stop)
        self.query_calls=0
        self.fetch_calls=0

    def _search(self,query,limit=6):
        self.query_calls+=1
        return [
            {"url":"https://marketplace.example/misc","title":"Not official"},
            {"url":"https://atlasmasterbatch.co.th/products/uv-stabilizer/",
             "title":"Atlas - UV Stabilizer Masterbatch"},
        ]

    def _fetch(self,url):
        self.fetch_calls+=1
        return {"status":200,"text":(
            "Atlas Masterbatch Co., Ltd. Our products: We manufacture UV stabilizer "
            "masterbatch for PP and PE film and moulded plastics. Our production team "
            "offers polymer processing and formulation support for outdoor packaging "
            "applications. Customers can contact our sales team to discuss additive "
            "performance needs and delivery documents.")}

    def test_no_matched_category_uses_neutral_query_instead_of_flame_bias(self):
        conn=self.connect()
        p={"id":"PRO-PROD","company_domain":"atlasmasterbatch.co.th"}
        query=E._query(p,conn)
        self.assertEqual(query,"site:atlasmasterbatch.co.th plastic additives products")
        self.assertNotIn("flame retardant",query)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM prospect_category_enrichment_runs").fetchone()[0],0) if E._table_exists(conn) else None
        conn.close()

    def test_existing_antioxidant_match_directs_search_without_promotion(self):
        conn=self.connect()
        code=conn.execute(
            "SELECT product_code FROM discovery_products WHERE category='Antioxidant' AND is_active=1 LIMIT 1"
        ).fetchone()[0]
        conn.execute(
            """INSERT INTO prospect_product_matches(
               id,candidate_id,product_code,match_type,match_score,
               reason,evidence_count,created_at,updated_at)
               VALUES('PM-ANTIOX','PRO-PROD',?,'strong',90,'synthetic_hint',0,?,?)""",
            (code,E.now_str(),E.now_str()),
        )
        conn.commit()
        p={"id":"PRO-PROD","company_domain":"atlasmasterbatch.co.th"}
        self.assertEqual(E._existing_category_hint(conn,p),"Antioxidant")
        self.assertEqual(
            E._query(p,conn),"site:atlasmasterbatch.co.th antioxidant polymer products",
        )
        self.assertTrue(P.category_promotion_preflight(conn,"PRO-PROD")["eligible"])
        self.assertFalse(P.category_promotion_preflight(conn,"PRO-PROD")["sku_purchase_proven"])
        conn.close()

    def test_uv_hals_uses_uv_query_and_localized_official_search(self):
        conn=self.connect()
        code=conn.execute(
            "SELECT product_code FROM discovery_products WHERE category='HALS' AND is_active=1 LIMIT 1"
        ).fetchone()[0]
        conn.execute(
            """INSERT INTO prospect_product_matches(
               id,candidate_id,product_code,match_type,match_score,
               reason,evidence_count,created_at,updated_at)
               VALUES('PM-HALS','PRO-PROD',?,'medium',30,'synthetic_hint',0,?,?)""",
            (code,E.now_str(),E.now_str()),
        )
        conn.commit()
        self.assertEqual(
            E._query({"id":"PRO-PROD","company_domain":"atlasmasterbatch.co.th"},conn),
            "site:atlasmasterbatch.co.th UV stabilizer plastic products",
        )
        self.assertEqual(
            E._query({"id":"PRO-PROD","company_domain":"polymeradditivi.it"},conn),
            "site:polymeradditivi.it stabilizzanti UV plastica prodotti",
        )
        self.assertEqual(
            E._query({"id":"PRO-PROD","company_domain":"polymeradditifs.fr"},conn),
            "site:polymeradditifs.fr stabilisants UV plastique produits",
        )
        conn.close()

    def test_strong_flame_match_beats_generic_uv_match(self):
        conn=self.connect()
        for idx,cat,match_type,score in (
            ("A","UV Absorber","medium",30),
            ("B","Flame Retardant","strong",80),
        ):
            code=conn.execute(
                "SELECT product_code FROM discovery_products WHERE category=? AND is_active=1 LIMIT 1",
                (cat,),
            ).fetchone()[0]
            conn.execute(
                """INSERT INTO prospect_product_matches(
                   id,candidate_id,product_code,match_type,match_score,
                   reason,evidence_count,created_at,updated_at)
                   VALUES(?,?,?, ?,?,'synthetic_hint',0,?,?)""",
                ("PM-"+idx,"PRO-PROD",code,match_type,score,E.now_str(),E.now_str()),
            )
        conn.commit()
        self.assertEqual(
            E._query({"id":"PRO-PROD","company_domain":"atlasmasterbatch.co.th"},conn),
            "site:atlasmasterbatch.co.th flame retardant plastic products",
        )
        conn.close()

    def test_run_once_uses_stored_category_hint_with_single_bounded_query(self):
        conn=self.connect()
        code=conn.execute(
            "SELECT product_code FROM discovery_products WHERE category='Antioxidant' AND is_active=1 LIMIT 1"
        ).fetchone()[0]
        conn.execute(
            """INSERT INTO prospect_product_matches(
               id,candidate_id,product_code,match_type,match_score,
               reason,evidence_count,created_at,updated_at)
               VALUES('PM-QUERY-TEST','PRO-PROD',?,'strong',90,'synthetic_hint',0,?,?)""",
            (code,E.now_str(),E.now_str()),
        )
        conn.commit();conn.close()
        observed=[]
        def search(query,limit=6):
            observed.append((query,limit))
            return []
        out=E.run_once(limit=1,searcher=search,fetcher=self._fetch)
        self.assertEqual(out["processed"],1)
        self.assertEqual(observed,[
            ("site:atlasmasterbatch.co.th antioxidant polymer products",E.SEARCH_RESULT_CAP),
        ])
        self.assertEqual(self.fetch_calls,0)
        self.assertEqual(out["new_official_category_pages"],0)
        self.assertTrue(out["no_outbound"])

    def test_verified_new_first_party_page_unlocks_human_category_only(self):
        conn=self.connect()
        self.assertEqual(len(E._eligible(conn)),1)
        # The new human-only downstream route is already eligible from a
        # verified manufacturing description, but it proves no additive SKU.
        initial=P.category_promotion_preflight(conn,"PRO-PROD")
        self.assertTrue(initial["eligible"],initial["reasons"])
        self.assertEqual(initial["categories"],["Masterbatch Production"])
        self.assertFalse(initial["sku_purchase_proven"])
        conn.close()
        result=E.run_once(limit=1,searcher=self._search,fetcher=self._fetch)
        self.assertEqual(result["processed"],1)
        self.assertEqual(result["new_official_category_pages"],1)
        self.assertEqual(result["provider_calls"],0)
        self.assertEqual(self.query_calls,1)
        self.assertEqual(self.fetch_calls,1)
        conn=self.connect()
        gate=P.category_promotion_preflight(conn,"PRO-PROD")
        self.assertTrue(gate["eligible"],gate["reasons"])
        self.assertIn("UV Stabilization",gate["categories"])
        self.assertEqual(conn.execute("SELECT discovery_status FROM prospect_candidates WHERE id='PRO-PROD'").fetchone()[0],"discovered")
        self.assertEqual(conn.execute("SELECT contact_research_attempts FROM prospect_candidates WHERE id='PRO-PROD'").fetchone()[0],2)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM prospect_contacts").fetchone()[0],1)
        e=conn.execute(
            "SELECT source_url,provenance,metadata_json FROM prospect_evidence WHERE provenance='official_category_enrichment'"
        ).fetchone()
        self.assertEqual(e["source_url"],"https://atlasmasterbatch.co.th/products/uv-stabilizer/")
        self.assertIn('"sku_purchase_proven": false',e["metadata_json"])
        conn.close()
        self.assertEqual(E.run_once(searcher=self._search,fetcher=self._fetch)["processed"],0)
        self.assertEqual(self.query_calls,1)

    def test_cached_first_party_url_fetched_when_live_search_is_offdomain(self):
        conn=self.connect()
        conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,evidence_type,source_url,source_title,raw_text,created_at)
               VALUES('PEV-HINT','PRO-PROD','web_search_result',
                      'https://atlasmasterbatch.co.th/products/uv-stabilizer/',
                      'Archived result','Unverified snippet',?)""",
            (E.now_str(),),
        )
        conn.commit();conn.close()
        def unrelated(query,limit=6):
            self.query_calls+=1
            return [{"url":"https://trade.example.org/plastics","title":"Directory"}]
        out=E.run_once(limit=1,searcher=unrelated,fetcher=self._fetch)
        self.assertEqual(out["new_official_category_pages"],1)
        self.assertEqual(out["results"][0]["page_inspected"],1)
        self.assertEqual(self.fetch_calls,1)
        self.assertEqual(self.query_calls,0)
        self.assertEqual(out["web_search_calls"],0)
        conn=self.connect()
        row=conn.execute(
            """SELECT metadata_json FROM prospect_evidence
               WHERE provenance='official_category_enrichment'"""
        ).fetchone()
        self.assertIn("crm_saved_discovery_url_checked",row["metadata_json"])
        self.assertTrue(P.category_promotion_preflight(conn,"PRO-PROD")["eligible"])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        conn.close()

    def test_saved_url_failure_falls_back_to_one_search_without_refetch(self):
        saved="https://atlasmasterbatch.co.th/products/archived"
        fresh="https://atlasmasterbatch.co.th/products/uv-stabilizer/"
        conn=self.connect()
        conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,evidence_type,source_url,source_title,raw_text,created_at)
               VALUES('PEV-OLD-HINT','PRO-PROD','web_search_result',
                      ?,'Archived page','Only an unverified snippet',?)""",
            (saved,E.now_str()),
        )
        conn.commit();conn.close()
        seen=[]
        def fetch(url):
            seen.append(url)
            return {"status":404,"text":""} if url==saved else self._fetch(url)
        def search(query,limit=6):
            self.query_calls+=1
            return [{"url":saved},{"url":fresh}]
        out=E.run_once(searcher=search,fetcher=fetch)
        self.assertEqual(out["new_official_category_pages"],1)
        self.assertEqual(out["web_search_calls"],1)
        self.assertEqual(seen,[saved,fresh])
        self.assertEqual(out["results"][0]["page_inspected"],2)
        conn=self.connect()
        self.assertFalse(conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0])
        self.assertFalse(conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0])
        conn.close()

    def test_saved_url_hint_order_preserves_active_and_hold_boundaries(self):
        conn=self.connect()
        conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('PEV-RANK-HINT','PRO-PROD','web_search_result',
                      'https://atlasmasterbatch.co.th/products/uv-stabilizer/',
                      'Unverified and not category proof',?)""",
            (E.now_str(),),
        )
        conn.commit()
        rows=[
            {"id":"ACTIVE","discovery_status":"discovered",
             "company_domain":"first.example.org"},
            {"id":"HELD-NO-HINT","discovery_status":"on_hold",
             "company_domain":"another.example.org"},
            {"id":"PRO-PROD","discovery_status":"on_hold",
             "company_domain":"atlasmasterbatch.co.th"},
        ]
        ordered=E._prefer_existing_official_url_hints(conn,rows)
        self.assertEqual([r["id"] for r in ordered],
                         ["ACTIVE","PRO-PROD","HELD-NO-HINT"])
        self.assertEqual(E._balance_daily_work(conn,ordered)[0]["id"],"ACTIVE")
        conn.close()

    def test_saved_hints_do_not_authorize_bad_urls_or_repeat_inspected_url(self):
        conn=self.connect()
        urls=(
            "https://external.example.org/products/uv-stabilizer",
            "http://atlasmasterbatch.co.th/products/uv-stabilizer",
            "https://atlasmasterbatch.co.th/careers/products",
            "https://atlasmasterbatch.co.th/products/uv?source=search",
            "https://sales.atlasmasterbatch.co.th/products/uv",
            "https://atlasmasterbatch.co.th/contact",
            "https://atlasmasterbatch.co.th/products/seen",
        )
        for i,url in enumerate(urls):
            conn.execute(
                """INSERT INTO prospect_evidence(
                     id,candidate_id,evidence_type,source_url,raw_text,created_at)
                   VALUES(?,'PRO-PROD','web_search_result',?,
                          'Search snippet does not prove offering',?)""",
                ("PEV-HINT-"+str(i),url,E.now_str()),
            )
        conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('PEV-SEEN','PRO-PROD','website_page',
                      'https://atlasmasterbatch.co.th/products/seen',
                      'General company description without category',?)""",
            (E.now_str(),),
        )
        conn.commit()
        hints=E._cached_official_product_urls(
            conn,{"id":"PRO-PROD","company_domain":"atlasmasterbatch.co.th"},
        )
        self.assertEqual(hints,[])
        conn.close()

    def test_duplicates_share_single_page_inspection_and_no_extra_search(self):
        conn=self.connect()
        url="https://atlasmasterbatch.co.th/products/uv-stabilizer/"
        conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('PEV-RESULT-HINT','PRO-PROD','web_search_result',
                      ?,'Search snippet only',?)""",(url,E.now_str()),
        )
        conn.commit();conn.close()
        search=lambda query,limit=6:[
            {"url":url,"title":"Same URL once"},
            {"url":url,"title":"Same URL again"},
        ]
        out=E.run_once(searcher=search,fetcher=self._fetch)
        self.assertEqual(out["results"][0]["page_inspected"],1)
        self.assertEqual(self.fetch_calls,1)
        self.assertEqual(out["new_official_category_pages"],1)
        self.assertEqual(out["web_search_calls"],0)

    def test_saved_first_party_urls_still_use_two_page_cap(self):
        conn=self.connect()
        for i in range(3):
            conn.execute(
                """INSERT INTO prospect_evidence(
                     id,candidate_id,evidence_type,source_url,raw_text,created_at)
                   VALUES(?,'PRO-PROD','web_search_result',?,
                          'Unverified result',?)""",
                ("PEV-PATH-"+str(i),
                 f"https://atlasmasterbatch.co.th/products/example-{i}",
                 E.now_str()),
            )
        conn.commit();conn.close()
        inspected=[]
        def not_found(url):
            inspected.append(url)
            return {"status":404,"text":""}
        out=E.run_once(searcher=lambda query,limit=6:[],fetcher=not_found)
        self.assertEqual(out["results"][0]["page_inspected"],E.MAX_INSPECTED_PAGES)
        self.assertEqual(len(inspected),E.MAX_INSPECTED_PAGES)
        self.assertEqual(out["new_official_category_pages"],0)
        self.assertEqual(out["web_search_calls"],0)

    def test_search_snippet_or_off_domain_cannot_be_source(self):
        def miss(query,limit=6):
            self.query_calls+=1
            return [{"url":"https://trade.example/atlas","title":"UV stabilizer masterbatch"},
                    {"url":"https://atlasmasterbatch.co.th/careers",
                     "title":"UV stabilizer masterbatch"}]
        out=E.run_once(searcher=miss,fetcher=self._fetch)
        self.assertEqual(out["new_official_category_pages"],0)
        self.assertEqual(self.fetch_calls,0)
        conn=self.connect()
        # Off-domain snippets did not add any *new* category-level proof.
        # Existing first-party manufacturer evidence is independently valid.
        gate=P.category_promotion_preflight(conn,"PRO-PROD")
        self.assertTrue(gate["eligible"],gate["reasons"])
        self.assertEqual(gate["categories"],["Masterbatch Production"])
        self.assertFalse(gate["sku_purchase_proven"])
        self.assertEqual(E.report(conn)["today_attempts"],1)
        conn.close()
        # Repeating an IDENTICAL query with no exact-domain URLs is not a
        # corrective search. It must not burn a second daily budget slot.
        self.assertEqual(E.run_once(searcher=miss,fetcher=self._fetch)["processed"],0)
        self.assertEqual(E.run_once(searcher=miss,fetcher=self._fetch)["processed"],0)

    def test_changed_official_category_query_can_have_one_corrective_probe(self):
        conn=self.connect()
        conn.execute(E.TABLE)
        conn.execute(
            """INSERT INTO prospect_category_enrichment_runs(
                 id,candidate_id,domain,status,query_text,inspected_urls,created_at)
               VALUES('OLD-QUERY','PRO-PROD','atlasmasterbatch.co.th',
                      'no_qualifying_official_product_page',
                      'site:atlasmasterbatch.co.th flame retardant plastic products',
                      0,?)""",
            (E.now_str(),),
        )
        conn.commit()
        self.assertEqual(len(E._eligible(conn)),1)
        new_query=E._query({"id":"PRO-PROD","company_domain":"atlasmasterbatch.co.th"},conn)
        conn.execute(
            "UPDATE prospect_category_enrichment_runs SET query_text=? WHERE id='OLD-QUERY'",
            (new_query,),
        )
        conn.commit()
        self.assertEqual(len(E._eligible(conn)),0)
        conn.close()

    def test_generic_nav_or_html_challenge_is_not_product_proof(self):
        def nav(url):
            self.fetch_calls+=1
            return {"status":200,"text":(
                "Home About Products Contact Our products: UV stabilizer masterbatch "
                "Flame Retardant Antioxidant. Toggle Nav Search News Careers " * 5)}
        outcome=E.run_once(searcher=self._search,fetcher=nav)
        self.assertEqual(outcome["new_official_category_pages"],0)
        conn=self.connect()
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM prospect_evidence WHERE provenance='official_category_enrichment'"
        ).fetchone()[0],0)
        conn.close()

    def test_wrong_hold_reason_never_researched(self):
        conn=self.connect()
        conn.execute("UPDATE prospect_candidates SET discovery_status='on_hold',contact_research_outcome='provider_retry',hold_reason='Provider outage' WHERE id='PRO-PROD'")
        conn.commit()
        self.assertEqual(len(E._eligible(conn)),0)
        conn.close()
        self.assertEqual(E.run_once(searcher=self._search,fetcher=self._fetch)["processed"],0)

    def test_old_product_guard_hold_is_searchable_but_not_released(self):
        conn=self.connect()
        conn.execute(
            """UPDATE prospect_candidates
               SET discovery_status='on_hold',
                   contact_research_outcome='relevant_gateway_guard_blocked',
                   hold_reason='Promotion Guard 尚未满足：缺少产品匹配证据'
               WHERE id='PRO-PROD'"""
        )
        conn.commit()
        self.assertEqual(len(E._eligible(conn)),1)
        conn.close()
        out=E.run_once(searcher=self._search,fetcher=self._fetch)
        self.assertEqual(out["new_official_category_pages"],1)
        conn=self.connect()
        self.assertEqual(conn.execute(
            "SELECT discovery_status FROM prospect_candidates WHERE id='PRO-PROD'"
        ).fetchone()[0],"on_hold")
        self.assertEqual(conn.execute(
            "SELECT contact_research_attempts FROM prospect_candidates WHERE id='PRO-PROD'"
        ).fetchone()[0],2)
        conn.close()

    def test_reject_url_tricks(self):
        domain="atlasmasterbatch.co.th"
        for url in (
            "http://atlasmasterbatch.co.th/products",
            "https://atlasmasterbatch.co.th.evil.net/products",
            "https://atlasmasterbatch.co.th:8080/products",
            "https://atlasmasterbatch.co.th@evil.net/products",
            "https://atlasmasterbatch.co.th/products/file.pdf",
            "https://atlasmasterbatch.co.th/contact",
            "https://atlasmasterbatch.co.th/products?id=123",
        ):
            self.assertFalse(E._safe_url(url,domain),url)

    def test_broken_search_url_run_can_repair_once_without_new_candidate_budget(self):
        conn=self.connect()
        conn.execute(E.TABLE)
        conn.execute(
            """INSERT INTO prospect_category_enrichment_runs(
              id,candidate_id,domain,status,query_text,search_results,
              inspected_urls,official_new_pages,created_at)
              VALUES('CAE-BAD-1','PRO-PROD','atlasmasterbatch.co.th',
              'no_qualifying_official_product_page','old query',6,0,0,?)""",
            (E.now_str(),),
        )
        conn.commit();conn.close()
        fix=E.recover_zero_fetch_parser_failures(
            searcher=self._search,fetcher=self._fetch,
        )
        self.assertEqual(fix["new_official_category_pages"],1)
        self.assertEqual(fix["provider_calls"],0)
        conn=self.connect()
        self.assertTrue(P.category_promotion_preflight(conn,"PRO-PROD")["eligible"])
        self.assertEqual(conn.execute(
            "SELECT status FROM prospect_category_enrichment_runs WHERE id='CAE-BAD-1'"
        ).fetchone()[0],"no_qualifying_official_product_page")
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM prospect_category_source_repairs"
        ).fetchone()[0],1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        conn.close()
        again=E.recover_zero_fetch_parser_failures(searcher=self._search,fetcher=self._fetch)
        self.assertEqual(again["processed"],0)

    def test_successful_or_failed_parser_repair_exhausts_30day_selection(self):
        conn=self.connect()
        conn.execute(E.TABLE)
        conn.execute(E.REPAIR_TABLE)
        conn.execute(
            """INSERT INTO prospect_category_enrichment_runs(
               id,candidate_id,domain,status,query_text,inspected_urls,
               created_at) VALUES('RUN-OLD','PRO-PROD','atlasmasterbatch.co.th',
               'no_qualifying_official_product_page','old search',0,?)""",
            (E.now_str(),),
        )
        conn.execute(
            """INSERT INTO prospect_category_source_repairs(
               candidate_id,source_run_id,status,inspected_urls,
               new_official_pages,created_at)
               VALUES('PRO-PROD','RUN-OLD','no_verified_page',2,0,?)""",
            (E.now_str(),),
        )
        conn.commit()
        self.assertEqual(len(E._eligible(conn)),0)
        attempts,repairs,used=E._recent_budget(
            conn,"PRO-PROD","2026-10-01 00:00:00",
        )
        self.assertEqual((len(attempts),len(repairs),used),(1,1,2))
        self.assertEqual(E.report(conn)["eligible_for_targeted_enrichment"],0)
        conn.close()
        self.assertEqual(E.run_once(searcher=self._search,fetcher=self._fetch)["processed"],0)
        self.assertEqual(self.query_calls,0)
        self.assertEqual(self.fetch_calls,0)

    def test_parser_repair_respects_urls_consumed_by_other_primary_attempt(self):
        conn=self.connect()
        conn.execute(E.TABLE)
        for run_id,status,inspected in (
            ("CAE-FIRST","no_qualifying_official_product_page",0),
            ("CAE-SECOND","no_qualifying_official_product_page",1),
        ):
            conn.execute(
                """INSERT INTO prospect_category_enrichment_runs(
                   id,candidate_id,domain,status,query_text,inspected_urls,
                   created_at) VALUES(?,'PRO-PROD','atlasmasterbatch.co.th',
                   ?,'old query',?,?)""",
                (run_id,status,inspected,E.now_str()),
            )
        conn.commit();conn.close()
        seen=[]
        def search(query,limit=6):
            return [
                {"url":"https://atlasmasterbatch.co.th/products/category-a"},
                {"url":"https://atlasmasterbatch.co.th/products/category-b"},
            ]
        def fetch(url):
            seen.append(url)
            return {"status":200,"text":"Home company information"*12}
        result=E.recover_zero_fetch_parser_failures(
            searcher=search,fetcher=fetch,
        )
        self.assertEqual(result["processed"],1)
        self.assertEqual(result["results"][0]["inspected_urls"],1)
        self.assertEqual(len(seen),1)
        conn=self.connect()
        _,repairs,used=E._recent_budget(conn,"PRO-PROD","2026-10-01 00:00:00")
        self.assertEqual((len(repairs),used),(1,2))
        self.assertEqual(len(E._eligible(conn)),0)
        conn.close()

    def test_balanced_daily_slot_favors_sanctioned_hold_once_per_day(self):
        conn=self.connect()
        conn.execute(E.TABLE)
        fake=[
            {"id":"ACTIVE-A","discovery_status":"discovered"},
            {"id":"ACTIVE-B","discovery_status":"discovered"},
            {"id":"HOLD-GUARDED","discovery_status":"on_hold"},
        ]
        self.assertEqual(E._balance_daily_work(conn,fake)[0]["id"],"ACTIVE-A")
        conn.execute(
            """INSERT INTO prospect_category_enrichment_runs(
               id,candidate_id,domain,status,created_at)
               VALUES('RUN-A','ACTIVE-A','active.example','no_qualifying_official_product_page',?)""",
            (E.now_str(),),
        )
        conn.commit()
        self.assertEqual(E._balance_daily_work(conn,fake)[0]["id"],"HOLD-GUARDED")
        conn.execute(
            """UPDATE prospect_candidates SET discovery_status='on_hold'
               WHERE id='PRO-PROD'"""
        )
        conn.execute(
            """INSERT INTO prospect_category_enrichment_runs(
               id,candidate_id,domain,status,created_at)
               VALUES('RUN-HOLD','PRO-PROD','atlasmasterbatch.co.th',
                      'no_qualifying_official_product_page',?)""",
            (E.now_str(),),
        )
        conn.commit()
        self.assertEqual(E._balance_daily_work(conn,fake)[0]["id"],"ACTIVE-A")
        conn.close()

