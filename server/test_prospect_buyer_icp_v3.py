import datetime as dt
import json
import sqlite3
import unittest
from zoneinfo import ZoneInfo
import db
import prospect_buyer_icp_v3 as I
import prospect_discovery_service as PDS
import prospect_discovery_run_service as RUN
from unittest.mock import patch

class BuyerICPTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        db.init_db(self.c)
        self.addCleanup(self.c.close)
        self.c.execute("UPDATE discovery_products SET is_active=1")
        self.c.execute("""INSERT INTO discovery_products(product_code,category,application_keywords_json,buyer_type_keywords_json,is_active) VALUES('MOCK-RUBBER','Rubber Antidegradant','["rubber","tire"]','["rubber compound manufacturer"]',1)""")
        self.c.commit()

    def test_catalog_scene_rotation_independent_of_seed(self):
        first=I.plan(self.c,"Italy",["AO-1010"])
        second=I.plan(self.c,"Italy",["HALS-770"])
        self.assertEqual(first,second)
        self.assertEqual({q["buyer_icp"] for q in first},{s[0] for s in I.SCENES})
        self.assertEqual(len({q["query"].casefold() for q in first}),len(first))
        self.assertEqual({q["language"] for q in first},{"it","en"})
        self.assertTrue(all(q["retrieval_only"] for q in first))
        self.assertFalse(any("AO-1010" in q["query"] or "HALS-770" in q["query"] for q in first))

    def test_all_enabled_market_plans_and_caps(self):
        for r in self.c.execute("select country from discovery_countries where is_enabled=1"):
            country=r[0]
            with self.subTest(country=country):
                queries=I.plan(self.c,country,["AO-1010"])
                self.assertTrue(queries)
                self.assertLessEqual(len(queries),PDS.MAX_QUERIES_PER_RUN)
                self.assertTrue(all(q["country"]==country for q in queries))
                self.assertEqual(len(I.plan(self.c,country,["AO-1010"],limit=2)),2)
                if country in I.MARKETS:
                    self.assertEqual(queries[0]["language"],I.MARKETS[country][0])

    def test_rotation_actual_success_not_failed(self):
        now=dt.datetime.now(ZoneInfo("Asia/Shanghai")).replace(microsecond=0)
        initial=I.plan(self.c,"Italy",["AO-1010"],as_of=now)
        first,second=initial[:2]
        run=RUN.create_run(self.c,product_codes=["AO-1010"],country="Italy",created_by="daily_acquisition")
        stamp=(now-dt.timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
        self.c.execute("update discovery_runs set status='completed',started_at=?,completed_at=?,progress_json=? where id=?",(stamp,stamp,json.dumps({"v3_query_outcomes":[{"query":first["query"],"status":"success"},{"query":second["query"],"status":"failed"}]}),run["id"]))
        self.c.commit()
        rotated=I.plan(self.c,"Italy",["HALS-770"],as_of=now)
        self.assertEqual(rotated[0]["query"],second["query"])
        self.assertEqual(rotated[-1]["query"],first["query"])

    def test_evidence_only_from_actual_pages_not_search_intent(self):
        for scene,terms in I.OUTPUTS.items():
            pages=[{"url":"https://alphacrest.example/products","text":"We manufacture "+terms[0]+" in our facility."}]
            self.assertIn(scene,{x["buyer_icp"] for x in I.evidence_scene(pages)})
        self.assertEqual(I.evidence_scene([{"url":"https://machines.example","text":"We supply machines for agricultural film manufacturers."}]),[])
        self.assertEqual(I.evidence_scene([]),[])
        self.assertEqual(I.evidence_scene([{"url":"https://machines.example","text":"We manufacture machinery for agricultural film."}]),[])
        self.assertEqual(I.evidence_scene([{"url":"https://film.example","text":"Fabricant films agricoles serre"}])[0]["buyer_icp"],"agricultural_film")
        self.assertTrue(RUN._commercial_search_result({"title":"ผู้ผลิตคอมพาวด์พลาสติกวิศวกรรม","url":"https://thai.example"},"thai.example","application",buyer_scene=True))


    def test_full_catalog_matching_and_provenance(self):
        run=RUN.create_run(self.c,product_codes=["AO-1010"],country="India",created_by="daily_acquisition",candidate_limit=1,strategy_context={"supply_recovery":{"web_search_only":True}})
        self.assertEqual(run["strategy_context"]["v3_buyer_icp"]["matching_catalog"],"all_active")
        calls=[]
        def searcher(query,limit=12):
            return [{"title":"Alphacrest Polymers Ltd. - India","url":"https://alphacrest.example/products","description":"Plastic masterbatch manufacturer India","provider":"synthetic"}]
        def researcher(website,products):
            calls.append({p["product_code"] for p in products})
            return {"pages":[{"url":"https://alphacrest.example/products","page_type":"homepage","text":"Alphacrest Polymers Ltd. About Us. We manufacture masterbatch and polymer compounds in India. HALS 770.","links":[]}],
                "company_type":"masterbatch","combined_text":"Alphacrest Polymers Ltd. About Us. We manufacture masterbatch and polymer compounds in India. HALS 770.",
                "emails":["contact@alphacrest.example"],"phones":["+91 1234567890"],"matches":[{"product_code":"HALS-770","match_type":"strong","match_score":40,"reason":"HALS 770 published product","evidence_count":1,"evidence":[{"source_url":"https://alphacrest.example/products"}]}]}
        result=RUN.execute_run(self.c,run["id"],searcher=searcher,researcher=researcher)
        self.assertEqual(result["new_candidates"],1)
        self.assertIn("HALS-770",calls[0])
        self.assertEqual(calls[0],{p["product_code"] for p in I.active_catalog(self.c)})
        self.assertEqual(self.c.execute("select product_code from prospect_product_matches").fetchone()[0],"HALS-770")
        evidence=self.c.execute("select product_code,raw_text from prospect_evidence where evidence_type='web_search_result'").fetchone()
        self.assertIsNone(evidence[0])
        self.assertTrue(json.loads(evidence[1])["retrieval_only"])
        self.assertEqual(self.c.execute("select count(*) from email_outbox").fetchone()[0],0)

    def test_cross_subject_research_rejected(self):
        run=RUN.create_run(self.c,product_codes=["AO-1010"],country="India",created_by="daily_acquisition",candidate_limit=1,strategy_context={"supply_recovery":{"web_search_only":True},"qg04_quality":{"enabled":True,"search_query_cap":1}})
        result=RUN.execute_run(self.c,run["id"],
            searcher=lambda *a,**k:[{"title":"Alphacrest Polymers Ltd. - India","url":"https://alphacrest.example/","description":"Masterbatch manufacturer India"}],
            researcher=lambda *_:{"pages":[{"url":"https://other.example/products","text":"We manufacture masterbatch HALS 770 in India","page_type":"products"}],"company_type":"masterbatch","combined_text":"We manufacture masterbatch in India"})
        self.assertEqual(result["new_candidates"],0)
        self.assertEqual(result["funnel_stats"]["cross_subject_evidence_rejected"],1)
        self.assertEqual(self.c.execute("select count(*) from prospect_product_matches").fetchone()[0],0)

    def test_manual_scope_unchanged(self):
        r=RUN.create_run(self.c,product_codes=["AO-1010"],country="India")
        self.assertFalse((r.get("strategy_context") or {}).get("v3_buyer_icp"))
        self.assertTrue(any(q.get("query_type")=="exact" for q in r["queries"]))

    def test_supplier_peer_never_converted_by_scene_query(self):
        run=RUN.create_run(self.c,product_codes=["AO-1010"],country="India",created_by="daily_acquisition",candidate_limit=1,strategy_context={"supply_recovery":{"web_search_only":True},"qg04_quality":{"enabled":True,"search_query_cap":1}})
        result=RUN.execute_run(self.c,run["id"],
            searcher=lambda *a,**k:[{"title":"MockChem Additives Ltd.","url":"https://mockchem.example/","description":"Antioxidant manufacturer and polymer additives supplier India"}],
            researcher=lambda *_:{"pages":[{"url":"https://mockchem.example/","page_type":"homepage","text":"MockChem Additives Ltd. About Us. We manufacture antioxidants for masterbatch manufacturers in India."}],"company_type":"manufacturer","combined_text":"MockChem Additives Ltd. We manufacture antioxidants for masterbatch manufacturers in India."})
        self.assertEqual(result["new_candidates"],0)
        self.assertGreater(result["funnel_stats"]["supplier_peer"],0)

    def test_extra_waves_unlock_subniche_local_and_english_queries_after_wave0_history(self):
        now=dt.datetime.now(ZoneInfo("Asia/Shanghai")).replace(microsecond=0)
        wave0=I.plan(self.c,"Germany",["AO-1010"],as_of=now)
        self.assertEqual(len(wave0),18)
        run=RUN.create_run(self.c,product_codes=["AO-1010"],country="Germany",created_by="daily_acquisition")
        stamp=(now-dt.timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
        # Mark all 18 wave-0 queries as executed in last 48h
        self.c.execute(
            "update discovery_runs set status='completed',started_at=?,completed_at=?,progress_json=? where id=?",
            (stamp,stamp,json.dumps({"v3_query_outcomes":[{"query":q["query"],"status":"success"} for q in wave0]}),run["id"]),
        )
        self.c.commit()
        expanded=I.plan(self.c,"Germany",["AO-1010"],as_of=now)
        wave0_set={q["query"] for q in wave0}
        self.assertEqual(len(expanded),PDS.MAX_QUERIES_PER_RUN)
        # Every returned query must be a brand-new Wave-1/Wave-2 sub-niche query, not repeating Wave-0
        self.assertTrue(all(q["query"] not in wave0_set for q in expanded))
        self.assertEqual(expanded[0]["language"],"de")
        self.assertIn("en",{q["language"] for q in expanded})

        # English-only market (Singapore) also unlocks Wave-1/Wave-2 after >= 3 executed queries
        sg0=I.plan(self.c,"Singapore",["AO-1010"],as_of=now)
        self.assertEqual(len(sg0),9)
        sg_run=RUN.create_run(self.c,product_codes=["AO-1010"],country="Singapore",created_by="daily_acquisition")
        self.c.execute(
            "update discovery_runs set status='completed',started_at=?,completed_at=?,progress_json=? where id=?",
            (stamp,stamp,json.dumps({"v3_query_outcomes":[{"query":q["query"],"status":"success"} for q in sg0[:4]]}),sg_run["id"]),
        )
        self.c.commit()
        sg_next=I.plan(self.c,"Singapore",["AO-1010"],as_of=now)
        self.assertGreater(len(sg_next),len(sg0))
        self.assertTrue(any(q["query"] not in {x["query"] for x in sg0} for q in sg_next))
