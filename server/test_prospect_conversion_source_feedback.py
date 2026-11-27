"""Isolated source-feedback tests with invented companies and no live lookups."""
import datetime as dt
import json
import sqlite3
import unittest

import prospect_conversion_source_feedback as F


class ConversionSourceFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        self.c.executescript("""
        CREATE TABLE discovery_runs(
            id TEXT PRIMARY KEY,created_by TEXT,status TEXT,started_at TEXT,
            country_scope TEXT,found_companies INTEGER,
            intent_stats_json TEXT,queries_json TEXT);
        CREATE TABLE prospect_candidates(
            id TEXT PRIMARY KEY,discovery_run_id TEXT,country TEXT,buyer_fit TEXT,
            country_validation_status TEXT,domain TEXT,website TEXT,
            contact_research_attempts INTEGER,discovery_status TEXT,
            crm_customer_id TEXT,created_at TEXT);
        CREATE TABLE prospect_contacts(
            candidate_id TEXT,verification_status TEXT,email TEXT,source_url TEXT,
            source_type TEXT,is_gateway INTEGER,role_type TEXT);
        CREATE TABLE email_outbox(
            customer_id TEXT,status TEXT,approval_status TEXT,
            reply_to_inbound_id TEXT,in_reply_to TEXT,subject TEXT);
        """)
        self.at=dt.datetime(2026,10,28,12)

    def tearDown(self):
        self.c.close()

    def make_country(self,country,n,*,official,origin="daily_acquisition",runs=6,
                     created="2026-10-26 09:00:00",researched=True):
        for i in range(runs):
            rid=f"{country}-run-{i}"
            self.c.execute(
                "INSERT INTO discovery_runs "
                "(id,created_by,status,started_at,country_scope,found_companies,queries_json,intent_stats_json) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (rid,origin,"completed",created,json.dumps([country]),50,
                 json.dumps([{"query_type":"application"}]),
                 json.dumps({"application":{"search_results":30,
                                            "candidates_created":n if i==0 else 0}})))
        for i in range(n):
            id=f"{country}-{i}"
            self.c.execute(
                "INSERT INTO prospect_candidates VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (id,f"{country}-run-{i%runs}",country,"target_buyer","confirmed",
                 f"{country.lower()}.example",f"https://{country.lower()}.example",
                 2 if researched else 0,"discovered",None,created))
            if i<official:
                self.c.execute(
                    "INSERT INTO prospect_contacts VALUES(?,?,?,?,?,?,?)",
                    (id,"accepted",f"info@{country.lower()}.example",
                     f"https://{country.lower()}.example/contact",
                     "company_contact_page",1,"general"))
        self.c.commit()

    def test_verified_official_contacts_preferred_to_raw_search_hits(self):
        self.make_country("Strong",8,official=4)
        self.make_country("Weak",8,official=0)
        out=F.report(self.c,as_of=self.at)
        self.assertEqual(out["directions"],{"Strong":"increase","Weak":"decrease"})
        self.assertEqual(out["countries"]["Strong"]["accepted_official_contact"],4)
        self.assertFalse(out["auto_promote"])

    def test_zero_result_saturation_only_after_sufficient_runs(self):
        self.make_country("Exhausted",0,official=0,runs=8)
        self.make_country("Exploratory",0,official=0,runs=2)
        out=F.report(self.c,as_of=self.at)
        self.assertEqual(out["directions"],{"Exhausted":"decrease"})

    def test_unaccepted_and_off_domain_contacts_are_not_credited(self):
        self.make_country("FalsePositive",8,official=4)
        self.c.execute(
            "UPDATE prospect_contacts SET source_url='https://directory.example/ads'")
        out=F.report(self.c,as_of=self.at)
        self.assertEqual(out["countries"]["FalsePositive"]["accepted_official_contact"],0)
        self.assertEqual(out["directions"]["FalsePositive"],"decrease")

    def test_manual_and_old_candidates_excluded(self):
        self.make_country("Imported",8,official=7,origin="manual_api")
        self.make_country("Old",8,official=7,created="2026-09-01 09:00:00")
        out=F.report(self.c,as_of=self.at)
        self.assertEqual(out["directions"],{})
        self.assertEqual(out["countries"],{})

    def test_approved_scheduled_sent_drafts_stay_counted(self):
        self.make_country("Active",8,official=4)
        self.c.execute(
            "UPDATE prospect_candidates SET discovery_status='promoted_to_crm',"
            "crm_customer_id='CUS-F1' WHERE id='Active-0'")
        self.c.execute(
            "UPDATE prospect_candidates SET discovery_status='promoted_to_crm',"
            "crm_customer_id='CUS-F2' WHERE id='Active-1'")
        for cid,status in [("CUS-F1","sent"),("CUS-F2","scheduled")]:
            self.c.execute("INSERT INTO email_outbox VALUES(?,?,?,?,?,?)",
                           (cid,status,"approved",None,None,"General additives sourcing"))
        out=F.report(self.c,as_of=self.at)
        m=out["countries"]["Active"]
        self.assertEqual(m["first_touch_draft_created"],2)
        self.assertEqual(m["first_touch_approved_or_sent"],2)
        self.assertEqual(m["promoted_awaiting_approval"],0)
        # Only the first run has provably single-intent candidate generation.
        # We must not fabricate query-level attribution for other runs.
        self.assertEqual(out["query_types"]["application"]["first_touch_draft_created"],1)

    def test_mixed_query_run_cannot_claim_downstream_attribution(self):
        self.make_country("Mixed",8,official=4)
        self.c.execute(
            "UPDATE discovery_runs SET queries_json=?,intent_stats_json=? WHERE id=?",
            (json.dumps([{"query_type":"application"},{"query_type":"buyer_type"}]),
             json.dumps({"application":{"search_results":10,"candidates_created":2},
                         "buyer_type":{"search_results":10,"candidates_created":1}}),
             "Mixed-run-0"))
        out=F.report(self.c,as_of=self.at)
        self.assertEqual(out["countries"]["Mixed"]["candidates"],8)
        self.assertLess(out["query_types"]["application"]["candidates"],8)
        self.assertEqual(out["query_type_attribution"].split(";")[0],
                         "single candidate-producing intent per run only")

    def test_mature_search_without_buyer_yield_deprioritized_only_as_query(self):
        self.make_country("Noisy",2,official=0,runs=35)
        # Extra search results are not buyers or qualified leads.
        self.c.execute(
            "UPDATE discovery_runs SET intent_stats_json=? WHERE country_scope=?",
            (json.dumps({"application":{"search_results":45,"candidates_created":0}}),
             json.dumps(["Noisy"])))
        out=F.report(self.c,as_of=self.at)
        self.assertEqual(out["query_directions"]["application"],"decrease")
        self.assertFalse(out["auto_promote"])

    def test_query_reordering_bounded_and_protected_probe(self):
        queries=[
            {"query_type":"buyer_type","qg11_source_probe":True},
            {"query_type":"exact"}, {"query_type":"application"},
            {"query_type":"buyer_strategy"}
        ]
        directions={"exact":"decrease","application":"increase"}
        ordered,changed=F.bounded_query_reorder(queries,directions)
        self.assertTrue(changed)
        self.assertEqual([r["query_type"] for r in ordered],
                         ["buyer_type","application","exact","buyer_strategy"])
        self.assertEqual(queries[1]["query_type"],"exact")
        self.assertFalse(F.bounded_query_reorder(queries,{} )[1])

    def test_reply_message_does_not_count_as_initial_draft(self):
        self.make_country("ReplyOnly",8,official=4)
        self.c.execute(
            "UPDATE prospect_candidates SET discovery_status='promoted_to_crm',"
            "crm_customer_id='CUS-REPLY' WHERE id='ReplyOnly-0'")
        self.c.execute("INSERT INTO email_outbox VALUES(?,?,?,?,?,?)",
            ("CUS-REPLY","sent","approved","INB-1","<msg@example.org>","Re: quote"))
        out=F.report(self.c,as_of=self.at)
        self.assertEqual(out["countries"]["ReplyOnly"]["first_touch_draft_created"],0)

    def test_zero_schema_degrades_neutral(self):
        self.c.execute("DROP TABLE prospect_contacts")
        self.assertEqual(F.report(self.c,as_of=self.at)["directions"],{})


if __name__=="__main__":
    unittest.main()
