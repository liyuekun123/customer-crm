"""Mock-only budget rollover, outcome accounting and quality ranking."""
import datetime as dt
import json
import os
import tempfile
import unittest

import db
import prospect_research_continuity as R
import agent_work_service as AWS
import daily_acquisition_service as DAS


class ResearchBudgetContinuityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "crm.db")
        self.previous_db_path = db.DB_PATH
        db.DB_PATH = self.path
        self.addCleanup(lambda: setattr(db, "DB_PATH", self.previous_db_path))
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)

    def seed(self, rid, stamp, records):
        self.conn.execute(
            """INSERT INTO agent_work_runs(
                 id,status,requested_limit,actor,started_at,finished_at,result_json
               ) VALUES(?,'completed',3,'daily_acquisition',?,?,?)""",
            (rid, stamp, stamp, json.dumps({"results": records})),
        )
        self.conn.commit()

    @staticmethod
    def outcome(cid, status, *, triage_reason=None, official=False):
        result = {"item": {"source_ref": cid}, "status": status}
        if triage_reason:
            result["triage"] = {
                "action": "deferred", "state_after": "deferred",
                "outcome": triage_reason,
            }
        elif official:
            result["research"] = {
                "action": "research_contacts", "accepted_contact_ids": ["C-MOCK"]
            }
        else:
            result["research"] = {"action": "research_contacts"}
        return result

    def test_distinct_budget_holds_waiting_and_counts_latest_outcome(self):
        self.seed("AWR-MOCK-1", "2026-10-26 08:00:00", [
            self.outcome("PRO-MOCK-A", "waiting", triage_reason="provider_retry"),
            self.outcome("PRO-MOCK-B", "waiting", triage_reason="relevant_no_verified_contact"),
        ])
        self.seed("AWR-MOCK-2", "2026-10-26 09:00:00", [
            self.outcome("PRO-MOCK-A", "researched", official=True),
            self.outcome("PRO-MOCK-C", "error"),
        ])
        before = self.conn.total_changes
        snap = R.budget_snapshot(
            self.conn, day="2026-10-26", timezone="Asia/Shanghai", hard_cap=3
        )
        self.assertEqual(self.conn.total_changes, before)
        self.assertEqual(snap["reserved_candidates"], 2)
        self.assertEqual(snap["latest_completed_candidates"], 1)
        self.assertEqual(snap["latest_waiting_candidates"], 1)
        self.assertEqual(snap["latest_error_candidates"], 1)
        self.assertEqual(snap["result_events"], 4)
        self.assertEqual(snap["repeated_selection_events"], 1)
        self.assertEqual(snap["waiting_reason_events"]["provider_retry"], 1)
        self.assertEqual(snap["latest_waiting_reasons"]["relevant_no_verified_contact"], 1)
        self.assertEqual(snap["accepted_contact_result_events"], 1)
        self.assertEqual(snap["remaining_slots"], 0)
        self.assertEqual(snap["chargeable_research_events"],4)
        self.assertEqual(snap["triage_event_spend"], 0)
        self.assertEqual(snap["triage_daily_cap"], 0)
        self.assertEqual(snap["next_reset_at"], "2026-10-27T00:00:00+08:00")
        self.assertTrue(snap["waiting_does_not_release_budget"])

    def test_only_proven_cache_or_preflight_skips_are_free(self):
        cache={"item":{"source_ref":"CACHE"},"status":"researched","research":{
            "action":"cached_company_contact_verified","website_requests":0,
            "created_outbox":False,"accepted_contact_ids":["C-CACHE"]}}
        skipped={"item":{"source_ref":"SKIP"},"status":"waiting","inventory_skipped":True}
        uncertain={"item":{"source_ref":"UNCERTAIN"},"status":"waiting","research":{
            "action":"cached_company_contact_verified"}}
        self.seed("AWR-CACHE", "2026-10-26 08:00:00",[
            cache,cache,skipped,uncertain,
            self.outcome("REAL","researched",official=True),
            self.outcome("REAL","researched",official=True),
            self.outcome("ERR","error")])
        out=R.budget_snapshot(self.conn,day="2026-10-26",timezone="Asia/Shanghai",hard_cap=50)
        self.assertEqual(out["result_events"],7)
        self.assertEqual(out["chargeable_research_events"],4)
        self.assertEqual(out["no_call_event_reasons"],{"cache_only":2,"inventory_preflight_skipped":1})
        self.assertEqual(out["remaining_slots"],46)
        preview=DAS.preview(self.conn,as_of=dt.datetime(2026,10,26,12))
        self.assertEqual(preview["metrics"]["research_budget_consumed"],4)
        self.assertEqual(preview["research_budget_continuity"]["remaining_slots"],46)
        self.assertEqual(preview["research_budget_continuity"]["unexplained_controller_reservations"],0)

    def test_scoped_prospect_budget_preserves_other_features_and_reservations(self):
        import account_limit_config as C
        import approval_budget_service as B
        from unittest.mock import patch
        defaults={"email":25,"whatsapp":8,"procurement_daily":25,"prospect_daily":1}
        modes={k:"per_account" for k in defaults}
        self.conn.execute("INSERT INTO crm_users(id,username,display_name,role,status) VALUES('usr_budget_i','budget_i','Iris','sales','active')")
        self.conn.execute("INSERT INTO customers(id,name,owner_user_id) VALUES('CUS-BUDGET','Owned Buyer','usr_alex')")
        self.conn.execute("INSERT INTO prospect_candidates(id,company_name,crm_customer_id) VALUES('PRO-A','Owned Buyer','CUS-BUDGET')")
        self.conn.execute("INSERT INTO prospect_candidates(id,company_name) VALUES('PRO-B','Unassigned Buyer')")
        self.conn.commit()
        C.update(self.conn,"usr_alex",modes,defaults)
        day="2026-10-26"
        def new_run(rid):
            self.conn.execute("INSERT INTO agent_work_runs(id,status,requested_limit,actor,started_at,result_json) VALUES(?,'running',1,'daily_acquisition',?,'{}')",(rid,day+" 10:00:00"))
            self.conn.commit()
        new_run("AWR-RESERVE")
        with patch.object(DAS,"business_date",return_value=day):
            a=R.reserve(self.conn,"AWR-RESERVE",{"source_ref":"PRO-A","state":"contacts"})
            self.assertEqual(a["research_budget_owner"],"usr_alex")
            self.assertIsNone(R.reserve(self.conn,"AWR-RESERVE",{"source_ref":"PRO-A","state":"contacts"}))
            b=R.reserve(self.conn,"AWR-RESERVE",{"source_ref":"PRO-B","state":"contacts"})
            self.assertEqual(b["research_budget_owner"],"usr_budget_i")
            self.assertIsNone(R.reserve(self.conn,"AWR-RESERVE",{"source_ref":"PRO-B","state":"contacts"}))
            # No research budget check on other task categories.
            item={"source_ref":"CUS-BUDGET","state":"provider_retry"}
            self.assertEqual(R.reserve(self.conn,"AWR-RESERVE",item),item)
            self.assertEqual(R.eligible_items(self.conn,[item,{"source_ref":"PRO-A","state":"contacts"}]),[item])
        snap=R.budget_snapshot(self.conn,day=day,timezone="Asia/Shanghai",hard_cap=50)
        self.assertEqual(snap["chargeable_research_events"],2)
        self.assertIsNone(snap["company_cap"])
        self.assertEqual(snap["remaining_slots"],0)
        self.assertTrue(B.check(self.conn,"email",customer_id="CUS-BUDGET")["allowed"])
        self.assertEqual(C.limits(self.conn)["procurement_daily"],25)
        modes["prospect_daily"]="company"
        C.update(self.conn,"usr_alex",modes,defaults)
        snap=R.budget_snapshot(self.conn,day=day,timezone="Asia/Shanghai",hard_cap=50)
        self.assertEqual(snap["company_cap"],1)
        self.assertEqual(snap["chargeable_research_events"],2)
        self.assertEqual(snap["remaining_slots"],0)
        self.assertEqual(R.budget_snapshot(self.conn,day="2026-10-27",timezone="Asia/Shanghai",hard_cap=50)["remaining_slots"],1)
        self.assertIsNone(self.conn.execute("SELECT crm_customer_id FROM prospect_candidates WHERE id='PRO-B'").fetchone()[0])

    def test_old_three_feature_config_keeps_legacy_research_default(self):
        import account_limit_config as C
        C.path(self.conn).write_text(json.dumps({"version":4,"defaults":{"email":25,"whatsapp":8,"procurement_daily":25},"modes":{"email":"per_account","whatsapp":"per_account","procurement_daily":"per_account"}}))
        d=C.read(self.conn)
        self.assertEqual(d["modes"]["prospect_daily"],"company")
        self.assertEqual(d["defaults"]["prospect_daily"],50)
        self.assertEqual(d["defaults"]["email"],25)

    def test_next_day_is_new_window_without_touching_old_records(self):
        self.seed("AWR-MOCK-PREV", "2026-10-26 23:59:59", [
            self.outcome("PRO-MOCK-X", "waiting", triage_reason="provider_retry")
        ])
        old = R.budget_snapshot(
            self.conn, day="2026-10-26", timezone="Asia/Shanghai", hard_cap=3
        )
        tomorrow = R.budget_snapshot(
            self.conn, day="2026-10-27", timezone="Asia/Shanghai", hard_cap=3
        )
        self.assertEqual(old["reserved_candidates"], 1)
        self.assertEqual(tomorrow["reserved_candidates"], 0)
        self.assertEqual(tomorrow["remaining_slots"], 3)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM agent_work_runs").fetchone()[0], 1)

    def test_quality_order_prefers_official_evidence_not_raw_website_score(self):
        common = {
            "state": "deep_research", "buyer_fit": "target_buyer",
            "contact_research_attempts": 0, "qg03_identity_verified": True,
            "website": "https://synthetic.example", "domain": "synthetic.example",
            "qg08_priority": 0, "review_priority": 55,
        }
        supported = {
            **common, "company_name": "Mock First Party",
            "qg03_next_action": "find_official_contact",
            "country_validation_status": "confirmed", "qg03_official_pages": 2,
            "v2_score": {"total_score": 40},
        }
        uncertain = {
            **common, "company_name": "Mock Unknown Country",
            "qg03_next_action": "verify_country",
            "country_validation_status": "likely", "qg03_official_pages": 0,
            "v2_score": {"total_score": 98},
        }
        self.assertGreater(R.quality_priority(supported), R.quality_priority(uncertain))
        self.assertEqual(
            sorted([uncertain, supported], key=AWS._priority_key)[0]["company_name"],
            "Mock First Party",
        )
        self.assertEqual(R.quality_priority({**supported, "contact_research_attempts": 2}), 0)

    def test_daily_triage_allocation_is_bounded_without_blocking_contact_research(self):
        # Owner's hard cap splits into independent stock-triage and new-prospect pools.
        self.assertEqual(R.triage_daily_cap(30), 7)
        self.assertEqual(R.triage_daily_cap(50), 12)
        self.assertEqual(R.triage_daily_cap(200), 50)
        self.assertEqual(R.triage_daily_cap(0), 0)
        self.assertEqual(R.triage_daily_cap(3), 0)
        # Dynamic scaling strictly per approved formula (ceil(stock * 25%), capped at 45%, 0 -> 0, NO floor 8)
        self.assertEqual(R.triage_daily_cap(300, stock_backlog=0), 0)
        self.assertEqual(R.triage_daily_cap(300, stock_backlog=1), 1)
        self.assertEqual(R.triage_daily_cap(300, stock_backlog=20), 5)
        self.assertEqual(R.triage_daily_cap(300, stock_backlog=268), 67)
        self.assertEqual(R.triage_daily_cap(300, stock_backlog=600), 135)
        # Stats query failure must fail conservatively to 0 (never expand quota)
        self.assertEqual(R.triage_daily_cap(300, stock_backlog=None, stats_failed=True), 0)
        self.assertEqual(R.triage_daily_cap(300, stock_backlog=200, stats_failed=True), 0)
        # Independent new-prospect pool scales by today_discovered * 2 + 20 and never overlaps stock pool
        stock_cap = R.triage_daily_cap(300, stock_backlog=268)
        self.assertEqual(R.new_research_daily_cap(300, today_discovered=7, stock_cap=stock_cap), 60)
        self.assertEqual(R.new_research_daily_cap(300, today_discovered=50, stock_cap=stock_cap), 120)
        self.assertLessEqual(
            stock_cap + R.new_research_daily_cap(300, today_discovered=200, stock_cap=stock_cap),
            300,
        )
        jobs=[
            {"source_ref":"PRO-MOCK-TRIAGE-1","state":"review_triage"},
            {"source_ref":"PRO-MOCK-RESEARCH","state":"deep_research"},
            {"source_ref":"PRO-MOCK-TRIAGE-2","state":"review_triage"},
        ]
        selected=AWS._select_research_work(
            jobs,limit=3,allowed={"review_triage","deep_research"},triage_slots=1,new_slots=1
        )
        self.assertEqual([x["source_ref"] for x in selected],
                         ["PRO-MOCK-RESEARCH","PRO-MOCK-TRIAGE-1"])
        no_triage=AWS._select_research_work(
            jobs,limit=3,allowed={"review_triage","deep_research"},triage_slots=0,new_slots=2
        )
        self.assertEqual([x["source_ref"] for x in no_triage],["PRO-MOCK-RESEARCH"])
        no_new=AWS._select_research_work(
            jobs,limit=3,allowed={"review_triage","deep_research"},triage_slots=2,new_slots=0
        )
        self.assertEqual([x["source_ref"] for x in no_new],["PRO-MOCK-TRIAGE-1","PRO-MOCK-TRIAGE-2"])

    def test_intraday_progressive_release_and_stock_quality_ranking(self):
        import datetime as dt
        from zoneinfo import ZoneInfo
        bj = ZoneInfo("Asia/Shanghai")
        # Midnight releases ~8.3%, noon ~59%, 21:00+ releases 100%
        r0 = R.intraday_release_ratio(day="2026-12-05", timezone="Asia/Shanghai", as_of=dt.datetime(2026, 12, 5, 0, 10, tzinfo=bj))
        r12 = R.intraday_release_ratio(day="2026-12-05", timezone="Asia/Shanghai", as_of=dt.datetime(2026, 12, 5, 12, 0, tzinfo=bj))
        r21 = R.intraday_release_ratio(day="2026-12-05", timezone="Asia/Shanghai", as_of=dt.datetime(2026, 12, 5, 21, 0, tzinfo=bj))
        self.assertLess(r0, 0.15)
        self.assertGreater(r12, 0.50)
        self.assertLess(r12, 0.70)
        self.assertEqual(r21, 1.0)
        self.assertLess(R.released_slots_for_time(67, r0), 10)
        self.assertEqual(R.released_slots_for_time(67, r21), 67)
        # Historical date stays 100%
        self.assertEqual(
            R.intraday_release_ratio(day="2026-12-04", timezone="Asia/Shanghai", as_of=dt.datetime(2026, 12, 5, 0, 10, tzinfo=bj)),
            1.0,
        )
        # Stock review_triage quality + market ranking puts focus high-quality ahead of low-quality/India
        kr_high = {
            "source_ref": "PRO-KR-HI", "state": "review_triage", "country": "South Korea",
            "buyer_fit": "target_buyer", "country_validation_status": "confirmed",
            "qg03_identity_verified": True, "qg03_official_pages": 2,
            "review_tier": "high", "contact_research_status": "contact_found", "contact_research_attempts": 0,
        }
        kr_low = {
            "source_ref": "PRO-KR-LO", "state": "review_triage", "country": "South Korea",
            "buyer_fit": "unknown", "country_validation_status": "unverified",
            "qg03_identity_verified": False, "qg03_official_pages": 0,
            "review_tier": "low", "contact_research_status": "no_contact_found", "contact_research_attempts": 3,
        }
        in_high = {
            "source_ref": "PRO-IN-HI", "state": "review_triage", "country": "India",
            "buyer_fit": "target_buyer", "country_validation_status": "confirmed",
            "qg03_identity_verified": True, "qg03_official_pages": 2,
            "review_tier": "high", "contact_research_status": "contact_found", "contact_research_attempts": 0,
        }
        self.assertGreater(R.quality_priority(kr_high), R.quality_priority(kr_low))
        picked = AWS._select_research_work([in_high, kr_low, kr_high], limit=3, allowed={"review_triage"}, triage_slots=3)
        self.assertEqual([x["source_ref"] for x in picked], ["PRO-KR-HI", "PRO-KR-LO", "PRO-IN-HI"])

    def test_grounded_ai_research_is_consumed_before_repeating_cold_website_pass(self):
        jobs=[
            {"source_ref":"GENERIC","state":"contacts","qg08_research_only":False},
            {"source_ref":"GROUNDED","state":"deep_research","qg08_research_only":True},
            {"source_ref":"CACHED","state":"cached_channel_verification"},
            {"source_ref":"TRIAGE","state":"review_triage"},
        ]
        chosen=AWS._select_research_work(jobs,limit=3,allowed={
            "cached_channel_verification","contacts","deep_research","review_triage"
        },triage_slots=1)
        self.assertEqual([x["source_ref"] for x in chosen],
                         ["CACHED","GROUNDED","GENERIC"])

    def test_cache_backlog_cannot_starve_real_research(self):
        jobs=[{"source_ref":f"C{i}","state":"cached_channel_verification"} for i in range(10)]+[
            {"source_ref":f"R{i}","state":"deep_research","qg08_research_only":True} for i in range(4)]
        allowed={"cached_channel_verification","deep_research"}
        selected=AWS._select_research_work(jobs,limit=3,allowed=allowed)
        self.assertEqual(sum(x["state"]=="cached_channel_verification" for x in selected),1)
        self.assertEqual(AWS._select_research_work(jobs,limit=1,allowed=allowed)[0]["state"],"deep_research")
        self.assertEqual(len(AWS._select_research_work(jobs[:10],limit=3,allowed=allowed)),3)

    def test_historical_triage_spend_blocks_only_triage_not_daily_cap_reset(self):
        self.seed("AWR-MOCK-TRIAGE", "2026-10-26 10:00:00", [
            {"item":{"source_ref":"PRO-MOCK-W","state":"review_triage"},
             "status":"waiting","triage":{
                 "action":"deferred","state_after":"deferred","outcome":"provider_retry"}},
        ])
        old=R.budget_snapshot(
            self.conn,day="2026-10-26",timezone="Asia/Shanghai",hard_cap=4,stock_backlog=4
        )
        self.assertEqual(old["triage_event_spend"],1)
        self.assertEqual(old["triage_daily_cap"],1)
        self.assertEqual(old["triage_remaining_slots"],0)
        self.assertEqual(old["remaining_slots"],3)
        new=R.budget_snapshot(
            self.conn,day="2026-10-27",timezone="Asia/Shanghai",hard_cap=4,stock_backlog=4
        )
        self.assertEqual(new["triage_remaining_slots"],1)
        # Real zero stock must strictly yield 0 triage cap (not 25% fallback)
        zero=R.budget_snapshot(
            self.conn,day="2026-10-27",timezone="Asia/Shanghai",hard_cap=300,stock_backlog=0
        )
        self.assertEqual(zero["triage_daily_cap"],0)
        self.assertEqual(zero["triage_remaining_slots"],0)

    def test_daily_preview_exposes_readonly_continuity_without_raising_cap(self):
        self.seed("AWR-MOCK-CAP", "2026-10-26 08:00:00", [
            self.outcome("PRO-MOCK-A", "waiting", triage_reason="provider_retry")
        ])
        before = self.conn.total_changes
        result = DAS.preview(self.conn, as_of=dt.datetime(2026,10,26,12))
        self.assertEqual(self.conn.total_changes, before)
        self.assertEqual(result["metrics"]["researched"], 0)
        self.assertEqual(result["metrics"]["research_budget_consumed"], 1)
        info = result["research_budget_continuity"]
        self.assertEqual(info["reserved_candidates"], 1)
        self.assertEqual(info["latest_waiting_candidates"], 1)
        self.assertEqual(info["hard_cap"], 50)
        self.assertFalse(info["reservation_reconciled"])
        self.assertEqual(info["remaining_slots"],49)
        self.assertTrue(info["cap_not_increased"])
        self.assertFalse(result["safety"]["auto_send"])

    def test_expired_triage_quota_does_not_block_independent_discovery(self):
        from unittest.mock import patch
        counts={
            "contacts":0,"deep_research":0,"review_triage":5,
            "cached_channel_verification":0,"review_backlog":0,
        }
        with patch.object(DAS.AGENT_WORK, "queue_snapshot", return_value={"counts":counts}):
            inventory=DAS._inventory(self.conn,triage_slots=0)
        self.assertEqual(inventory["research_triage_backlog"],5)
        self.assertEqual(inventory["research_triage_executable_backlog"],0)
        self.assertEqual(inventory["research_backlog"],0)


if __name__ == "__main__":
    unittest.main()
