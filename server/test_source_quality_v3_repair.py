"""Synthetic regression coverage for the DS-05/V3 repair."""
import datetime as dt
import json
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch
import acquisition_supply_controller as SUP
import prospect_source_pilot as P
import prospect_source_quality as Q
import prospect_source_lifecycle_v3 as L

class SourceRepair(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        self.c.executescript((Path(__file__).parent/"schema.sql").read_text())
        self.addCleanup(self.c.close)
        self.now=dt.datetime(2026,11,27,10)
        self.sid="SRC-NL-ASSOC-NRK"
        self.unready="SRC-TH-ASSOC-TBIA"
        for sid,country in ((self.sid,"Netherlands"),(self.unready,"Thailand")):
            self.c.execute("""INSERT INTO discovery_source_registry
                (id,source_name,country,source_type,provider_type,entry_url,source_only,
                 is_public,is_enabled,crawl_health,created_at,updated_at)
                VALUES(?,?,?,'association','association_directory',?,1,1,1,'healthy',?,?)""",
                (sid,sid,country,"https://"+sid.lower()+".example/",self.now.isoformat(sep=" "),self.now.isoformat(sep=" ")))
    def put(self,n,b,sid=None):
        sid=sid or self.sid
        country="Thailand" if sid==self.unready else "Netherlands"
        at=(self.now-dt.timedelta(minutes=60-n)).isoformat(sep=" ")
        b={"mode":"nrk_member_verified_buyer_recovery",**b}
        self.c.execute("""INSERT INTO discovery_runs(id,created_by,status,started_at,completed_at,
            product_scope,country_scope,progress_json) VALUES(?,'daily_acquisition','completed',?,?, '[]',?,?)""",
            (str(n),at,at,json.dumps([country]),json.dumps({"source_pilot_stats":{sid:b}})))
    def health(self):
        return SUP.source_health(self.c,{"timezone":"Asia/Shanghai"},as_of=self.now)
    def test_readiness_at_planner_and_dispatch_no_network(self):
        h=self.health()
        self.assertNotIn(self.unready,h["ordered_source_ids"])
        self.assertIn(self.sid,h["ordered_source_ids"])
        item=next(x for x in h["sources"] if x["source_id"]==self.unready)
        self.assertEqual(item["status"],"not_ready")
        stats=P.AutonomousStats()
        with patch.object(P.PAS,"discover",side_effect=AssertionError("network called")),patch.object(P.PSIR,"recover_source",side_effect=AssertionError("network called")):
            out=P.collect_enabled_source_results(self.c,source_type="association",country="Thailand",product_codes=[],stats=stats)
        self.assertEqual(out,[])
        self.assertTrue(stats[self.unready]["lifecycle_skipped"])
        self.assertEqual(stats[self.unready]["skip_reason"],"provider_not_ready")
    def test_history_failure_clears_and_skip_not_a_run(self):
        self.put(1,{"errors":["fetch_failed"],"scan_failed":True})
        self.put(2,{"resolved_domains":["https://www.a.example/p","b.example"],"resolved_company_domains":2,"source_pool_scanned":100})
        self.put(3,{"lifecycle_skipped":True,"errors":["fetch_failed"]})
        self.put(4,{"resolved_domains":["a.example"],"resolved_company_domains":1,"source_pool_scanned":100})
        self.put(5,{"mode":"not_pilot_ready","errors":["enabled_source_not_pilot_ready"]},self.unready)
        h=self.health();d=Q.build_dashboard(self.c,source_health_model=h)
        s=next(x for x in d["sources"] if x["source_id"]==self.sid)
        self.assertEqual(s["current_errors"],[])
        self.assertEqual(s["historical_failure_count"],1)
        self.assertEqual(s["crawl_health"],"healthy")
        self.assertEqual(s["run_count"],3)
        self.assertEqual(s["skipped_runs"],1)
        self.assertEqual(s["unique_observed_domains"],2)
        self.assertEqual(d["totals"]["scanned"],200)
        self.assertEqual(d["totals"]["unique_observed_domains"],2)
        self.assertEqual(d["totals"]["ready_sources"],1)
        self.assertEqual(d["totals"]["skipped_runs"],2)
        self.assertEqual(s["last_attempt"]["run_id"],"4")
    def test_identity_signal_not_transport_failure(self):
        self.put(1,{"errors":["recovery_compatible"],"resolved_company_domains":2})
        self.put(2,{"errors":["identity_extracted_but_unresolved"],"resolved_company_domains":1})
        h=self.health();s=next(x for x in h["sources"] if x["source_id"]==self.sid)
        self.assertEqual(s["status"],"identity_unresolved")
        self.assertEqual(s["error_streak"],0)
        self.assertEqual(s["failure_24h"],0)
    def test_repeat_same_unconsumed_window_cools_without_losing_cursor(self):
        cursor={"offset":5,"cycle_complete":False}
        b={"resolved_domains":["a.example"],"coverage_truncated":True,"scan_cursor":cursor}
        self.put(1,b);self.put(2,b)
        state=L.source_state(self.c,self.sid,"Netherlands",as_of=self.now)
        self.assertEqual(state["state"],"partial_window_retry")
        self.assertTrue(state["active"])
        self.assertEqual(state["scan_cursor"],cursor)
        self.assertFalse(L.source_state(self.c,self.sid,"Netherlands",as_of=self.now+dt.timedelta(hours=2))["active"])
        self.put(3,{**b,"scan_cursor":{"offset":10,"cycle_complete":False}})
        self.assertEqual(L.source_state(self.c,self.sid,"Netherlands",as_of=self.now)["state"],"partial_coverage")
    def test_loss_reconstruction_only_with_exact_counter_invariant(self):
        raw={"mode":"nrk_member_verified_buyer_recovery","identity_extracted":5,
             "resolved_company_domains":3,"source_pool_selected":1,
             "source_pool_prefilter_rejected":4,"funnel_rejected":5,"website_fetch_reject":1}
        n=Q._normalized_run(raw)["losses"]
        self.assertEqual(n["source_identity_unresolved"],2)
        self.assertEqual(n["source_buyer_gate_reject"],2)
        self.assertEqual(n["website_fetch_reject"],1)
        self.assertEqual(Q._normalized_run({**raw,"source_pool_prefilter_rejected":3})["losses"]["source_identity_unresolved"],0)
    def test_status_history_not_lost_behind_web_only_runs(self):
        self.put(1,{"errors":["fetch_failed"],"scan_failed":True})
        for n in range(110):
            at=(self.now-dt.timedelta(minutes=1)).isoformat(sep=" ")
            self.c.execute("""INSERT INTO discovery_runs(id,created_by,status,started_at,completed_at,
                 product_scope,country_scope,progress_json) VALUES(?,'daily_acquisition','completed',?,?,'[]','[]','{}')""",(f"WEB{n}",at,at))
        h=self.health();s=next(x for x in h["sources"] if x["source_id"]==self.sid)
        self.assertEqual(s["last_attempt_kind"],"error")
        self.assertEqual(s["last_attempt_at"],(self.now-dt.timedelta(minutes=59)).isoformat(sep=" "))
