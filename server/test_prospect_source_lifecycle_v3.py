import datetime as dt
import json
import sqlite3
import unittest
from unittest.mock import patch
import prospect_source_lifecycle_v3 as L
import prospect_nrk_provider as NRK
import prospect_unionplast_provider as U
import qg06_novelty_conversion as Q
import prospect_public_source_crawler as C

class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        self.c.execute("""CREATE TABLE discovery_runs(id TEXT,created_by TEXT,status TEXT,completed_at TEXT,started_at TEXT,country_scope TEXT,product_scope TEXT,queries_json TEXT,progress_json TEXT,funnel_stats_json TEXT,found_companies INT,new_candidates INT)""")
        self.addCleanup(self.c.close)
        self.now=dt.datetime(2026,11,24,12)
    def put(self,i,domains=None,errors=None,new=0,cursor=None,outcomes=None,product="AO-168",country="Italy",owner="daily_acquisition"):
        t=(self.now-dt.timedelta(minutes=10*(4-i))).isoformat(sep=" ")
        b={"mode":"provider","resolved_domains":domains or [],"errors":errors or [],"candidate_created":new}
        if cursor is not None:b["scan_cursor"]=cursor
        progress={"source_pilot_stats":{"S":b},"processed_queries":1}
        if outcomes is not None:progress["v3_query_outcomes"]=outcomes
        self.c.execute("INSERT INTO discovery_runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(str(i),owner,"completed",t,t,json.dumps([country]),json.dumps([product]),json.dumps([{"query":"masterbatch manufacturer Italy"}]),json.dumps(progress),"{}",2,new))
    def state(self,now=None):return L.source_state(self.c,"S","Italy",as_of=now or self.now)
    def test_repeated_fingerprint_and_recovery(self):
        self.put(1,["https://www.a.example/path","b.example"])
        self.put(2,["b.example","a.example"])
        self.assertEqual(self.state()["state"],"repeated_result")
        self.assertTrue(self.state()["active"])
        self.put(3,["a.example","b.example"])
        self.assertTrue(self.state()["active"])
        self.assertFalse(self.state(self.now+dt.timedelta(hours=25))["active"])
        self.put(4,["c.example"],new=1)
        self.assertEqual(self.state()["state"],"productive")
    def test_timeout_empty_partial_and_manual(self):
        self.put(1,[],errors=["TimeoutError"])
        self.assertEqual(self.state()["state"],"failure")
        self.put(2,[])
        self.assertEqual(self.state()["state"],"coverage_unknown")
        self.put(3,["a.example"],cursor={"offset":5,"cycle_complete":False})
        self.assertEqual(self.state()["state"],"partial_coverage")
        self.assertFalse(self.state()["active"])
        self.put(4,["a.example"],errors=["timeout"],owner="manual_api")
        self.assertEqual(self.state()["state"],"partial_coverage")
    def test_cross_sku_only_actual_success_and_country(self):
        q={"query":"masterbatch manufacturer Italy"}
        self.put(1,outcomes=[{**q,"status":"failed"}])
        x=Q.query_decision(self.c,country="Italy",product_codes=["AO-1010"],queries=[q,q],as_of=self.now)
        self.assertEqual(len(x["queries"]),1)
        self.assertEqual(x["novel_count"],1)
        self.put(2,outcomes=[{**q,"status":"success"}])
        self.assertEqual(Q.query_decision(self.c,country="Italy",product_codes=["AO-1010"],queries=[q],as_of=self.now)["novel_count"],0)
        self.assertEqual(Q.query_decision(self.c,country="France",product_codes=["AO-1010"],queries=[q],as_of=self.now)["novel_count"],1)
    def test_nrk_resume_and_wrap(self):
        rows=[{"company_name":f"Mock {i} plastics","website":f"https://mock{i}.example"} for i in range(8)]
        with patch.object(NRK,"collect_member_page",return_value=(rows,NRK.MAX_PAGES-1)),patch.object(NRK,"buyer_score",return_value=1),patch.object(NRK.R,"resolve_official_site",return_value={"status":"unresolved"}):
            one=NRK.recover_source({},identity_limit=3,scan_cursor={})
            two=NRK.recover_source({},identity_limit=3,scan_cursor=one["scan_cursor"])
            three=NRK.recover_source({},identity_limit=3,scan_cursor=two["scan_cursor"])
        self.assertFalse(set(x["company_name"] for x in one["identities"]) & set(x["company_name"] for x in two["identities"]))
        self.assertEqual(three["scan_cursor"]["offset"],0)
        self.assertTrue(three["scan_cursor"]["cycle_complete"])
        self.assertEqual(three["scan_cursor"]["page"],0)
    def test_unionplast_resume(self):
        rows=[{"company_name":f"Mock {i}","profile_url":f"https://directory.example/{i}"} for i in range(6)]
        with patch.object(U,"collect_transformer_page",return_value=(rows,1,2)),patch.object(U,"PROFILE_SAMPLE_LIMIT",2),patch.object(U,"_fetch",return_value=""),patch.object(U,"profile_score",return_value=1):
            one=U.recover_source({},scan_cursor={})
            two=U.recover_source({},scan_cursor=one["scan_cursor"])
        self.assertEqual(one["scan_cursor"]["offset"],2)
        self.assertEqual(two["scan_cursor"]["offset"],4)
        self.assertNotEqual(one["identities"],two["identities"])

    def test_window_change_restarts_and_never_marks_unseen_pages_exhausted(self):
        rows=[{"company_name":f"Mock {i}","website":f"https://mock{i}.example"} for i in range(6)]
        first,cursor=L.scan_window(rows,2,{})
        second,cursor=L.scan_window(rows,2,cursor)
        self.assertEqual(second,rows[2:4])
        changed=[{"company_name":"New","website":"https://new.example"}]+rows
        selected,new=L.scan_window(changed,2,cursor)
        self.assertEqual(selected,changed[:2])
        self.assertFalse(new["cycle_complete"])

    def test_directory_pagination_and_cap_resume(self):
        entry="https://directory.example/list"
        page2="https://directory.example/list?page=2"
        pages={entry:'<a href="https://a.example/">A Plastics Ltd.</a><a href="https://b.example/">B Plastics Ltd.</a><a href="?page=2">Next</a>',
               page2:'<a href="https://c.example/">C Plastics Ltd.</a>'}
        calls=[]
        def fetch(url):
            calls.append(url)
            return pages[url]
        opts=dict(directory_urls=[entry],country="Italy",product_codes=[],provider_id="S",source_type="association_directory",fetcher=fetch,limit=1)
        cursor={};roots=[]
        for _ in range(6):
            report=C.crawl(**opts,scan_cursor=cursor)
            roots.extend(x["url"] for x in report["rows"])
            cursor=report["diagnostics"]["scan_cursor"]
            if cursor["cycle_complete"]:break
        self.assertTrue(cursor["cycle_complete"])
        self.assertEqual(roots,["https://a.example/","https://b.example/","https://c.example/"])
        self.assertIn(page2,calls)
    def test_directory_failure_retains_pending_page(self):
        url="https://directory.example/list"
        def fail(_):raise TimeoutError("synthetic")
        result=C.crawl(directory_urls=[url],country="Italy",product_codes=[],provider_id="S",
            source_type="association_directory",fetcher=fail,scan_cursor={})
        diag=result["diagnostics"]
        self.assertEqual(diag["directory_pages_failed"],1)
        self.assertIn(url,diag["scan_cursor"]["pending_pages"])
        self.assertFalse(diag["scan_cursor"]["cycle_complete"])
    def test_short_cooldown_defers_web_then_allows_bounded_probe(self):
        self.put(1,outcomes=[{"query":"masterbatch manufacturer Italy","status":"success"}])
        q=[{"query":"masterbatch manufacturer Italy"}]
        first=Q.query_decision(self.c,country="Italy",product_codes=["UV-531"],queries=q,as_of=self.now)
        self.assertTrue(first["source_only"])
        later=Q.query_decision(self.c,country="Italy",product_codes=["UV-531"],queries=q,as_of=self.now+dt.timedelta(hours=7))
        self.assertTrue(later["queries"][0]["v3_repeat_probe"])
        self.assertFalse(later["source_only"])

    def test_unconsumed_results_keep_old_cursor(self):
        old={"offset":4,"cycle_complete":False}
        b={"offered_rows":5,"evaluated_rows":1,"scan_cursor":{"offset":9},"lifecycle":{"scan_cursor":old}}
        self.assertTrue(L.preserve_unconsumed_cursor(b))
        self.assertEqual(b["scan_cursor"],old)
        self.assertTrue(b["coverage_truncated"])
        complete={"offered_rows":5,"evaluated_rows":5,"scan_cursor":{"offset":9}}
        self.assertFalse(L.preserve_unconsumed_cursor(complete))
        self.assertEqual(complete["scan_cursor"],{"offset":9})
