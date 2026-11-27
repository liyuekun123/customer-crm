"""QG-13 safe external hint search for held, evidence-exhausted buyers."""
import os
import tempfile
import unittest
import datetime as dt
from unittest import mock

import db
import qg13_held_evidence as Q


class QG13Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=os.path.join(self.tmp.name,"crm.db")
        p=mock.patch.object(Q,"get_conn",side_effect=lambda:db.get_conn(self.path))
        p.start()
        self.addCleanup(p.stop)
        c=db.get_conn(self.path)
        db.init_db(c)
        stamp=db.now_str()
        for cid,name,domain,country_status in (
            ("PRO-0074","Thaipigment","thaipigment.example","confirmed"),
            ("PRO-0075","Merick Polymers","merickpolymers.example","likely"),
        ):
            c.execute(
                """INSERT INTO prospect_candidates(
                   id,company_name,country,domain,website,buyer_fit,
                   country_validation_status,discovery_status,contact_research_status,
                   contact_research_attempts,contact_research_outcome,
                   next_contact_review_at,hold_reason,created_at,updated_at)
                   VALUES(?,?,'Thailand',?,?,'target_buyer',?,
                   'on_hold','review_triaged',2,'relevant_no_verified_contact',
                   '2026-11-25 05:00:00','No verified official buyer',?,?)""",
                (cid,name,domain,"https://"+domain,country_status,stamp,stamp),
            )
            c.execute(
                """INSERT INTO prospect_evidence(
                   id,candidate_id,evidence_type,source_url,raw_text,created_at)
                   VALUES(?,?,'website_page',?,'Official polymer products and masterbatch distributor in Thailand.',?)""",
                ("EV-"+cid,cid,"https://"+domain,stamp),
            )
        c.commit();c.close()
        self.calls=0

    def _search(self,query,limit=5):
        self.calls+=1
        company="Merick Polymers" if "Merick" in query else "Thaipigment"
        return [
            {"url":"https://plastics-association.example/members/"+company.lower().replace(" ","-"),
             "title":company+" - Plastics Association Member Directory",
             "description":company+" commercial plastics and masterbatch production."},
            {"url":"https://unrelated.example/listings","title":"Masterbatch buyers",
             "description":"Unrelated plastics industry page."},
        ]

    def test_held_buyer_search_generates_weak_hints_without_promotion(self):
        result=Q.run_once(limit=2,searcher=self._search)
        self.assertEqual(result["processed"],1)
        self.assertEqual(self.calls,2)
        self.assertEqual(sum(x["new_unverified_hints"] for x in result["results"]),1)
        self.assertEqual(result["results"][0]["gap"],"official_contact_source")
        self.assertEqual(result["results"][0]["allocation"],"pre_due_independent_probe")
        c=db.get_conn(self.path)
        for cid in ("PRO-0074","PRO-0075"):
            p=c.execute(
                "SELECT discovery_status,contact_research_attempts,next_contact_review_at FROM prospect_candidates WHERE id=?",
                (cid,),
            ).fetchone()
            self.assertEqual(p["discovery_status"],"on_hold")
            self.assertEqual(p["contact_research_attempts"],2)
            self.assertEqual(p["next_contact_review_at"],"2026-11-25 05:00:00")
        self.assertEqual(c.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        for r in c.execute("SELECT evidence_type,provenance,metadata_json FROM prospect_evidence WHERE evidence_type=?",(Q.EVIDENCE_TYPE,)):
            self.assertEqual(r["provenance"],"qg13:search_snippet_not_independent_verified")
            self.assertIn('"not_confirmed_import": true',r["metadata_json"])
        c.close()

    def test_repeat_scan_is_zero_and_web_not_called(self):
        Q.run_once(limit=2,searcher=self._search)
        again=Q.run_once(limit=2,searcher=self._search)
        self.assertEqual(again["processed"],0)
        self.assertEqual(self.calls,2)

    def test_rejected_and_normal_candidates_not_researched(self):
        c=db.get_conn(self.path)
        c.execute("UPDATE prospect_candidates SET discovery_status='rejected' WHERE id='PRO-0074'")
        c.execute("UPDATE prospect_candidates SET discovery_status='discovered' WHERE id='PRO-0075'")
        c.commit();c.close()
        res=Q.run_once(limit=2,searcher=self._search)
        self.assertEqual(res["processed"],0)
        self.assertEqual(self.calls,0)

    def test_failed_search_is_recorded_and_not_retried(self):
        def broken(*args,**kwargs):
            self.calls+=1
            raise RuntimeError("network outage")
        first=Q.run_once(limit=1,searcher=broken)
        self.assertEqual(first["processed"],1)
        self.assertEqual(first["results"][0]["status"],"source_unavailable")
        second=Q.run_once(limit=2,searcher=broken)
        self.assertEqual(second["processed"],0)
        self.assertEqual(self.calls,2)
        self.assertEqual(Q.run_once(searcher=broken)["processed"],0)

    def test_due_review_uses_reserved_second_slot_without_unholding(self):
        first=Q.run_once(limit=2,searcher=self._search)
        self.assertEqual(first["processed"],1)
        c=db.get_conn(self.path)
        c.execute("UPDATE prospect_candidates SET next_contact_review_at='2026-10-01 00:00:00' WHERE id='PRO-0075'")
        c.commit();c.close()
        second=Q.run_once(limit=2,searcher=self._search)
        self.assertEqual(second["processed"],1)
        self.assertEqual(second["results"][0]["gap"],"legal_identity_country")
        self.assertEqual(second["results"][0]["allocation"],"due_review_probe")
        self.assertEqual(self.calls,4)
        c=db.get_conn(self.path)
        self.assertEqual(c.execute("SELECT discovery_status FROM prospect_candidates WHERE id='PRO-0075'").fetchone()[0],"on_hold")
        self.assertEqual(c.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)
        c.close()

    def test_unproductive_identical_probe_is_suppressed_after_cooldown(self):
        Q.run_once(limit=1,searcher=lambda q,limit=5: [])
        c=db.get_conn(self.path)
        after=dt.datetime.now(Q.TZ)+dt.timedelta(days=16)
        eligible=Q._eligible(c,as_of=after)
        # PRO-0074 is not eligible again solely because 14 days passed.
        self.assertNotIn("PRO-0074",[p["id"] for p in eligible])
        stamp=(dt.datetime.now(Q.TZ)+dt.timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        c.execute(
            """INSERT INTO prospect_evidence(
                id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('EV-MATERIAL-NEW','PRO-0074','website_page',
                      'https://thaipigment.example/new-contact',
                      'Independent freshly published original company sales contacts and polymer products.',?)""",
            (stamp,),
        )
        c.commit()
        self.assertIn("PRO-0074",[p["id"] for p in Q._eligible(c,as_of=after)])
        c.close()

    def test_weak_search_hint_never_counts_as_changed_evidence(self):
        Q.run_once(limit=1,searcher=lambda q,limit=5: [])
        c=db.get_conn(self.path)
        stamp=(dt.datetime.now(Q.TZ)+dt.timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        c.execute(
            """INSERT INTO prospect_evidence(
                id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('EV-UNVERIFIED-NEW','PRO-0074','held_external_search_hint',
                      'https://directory.example/market-list',
                      'Search snippet only, unverified',?)""",
            (stamp,),
        )
        c.commit()
        later=dt.datetime.now(Q.TZ)+dt.timedelta(days=16)
        self.assertNotIn("PRO-0074",[p["id"] for p in Q._eligible(c,as_of=later)])
        c.close()

    def test_offsite_website_page_does_not_unlock_search_spend(self):
        c=db.get_conn(self.path)
        c.execute(
            """UPDATE prospect_evidence SET source_url='https://directory.example/unknown'
               WHERE candidate_id='PRO-0074' AND evidence_type='website_page'"""
        )
        c.commit()
        self.assertNotIn("PRO-0074",[p["id"] for p in Q._eligible(c)])
        c.close()

    def test_allocation_prefers_near_conversion_then_due_date(self):
        c=db.get_conn(self.path)
        c.execute("UPDATE prospect_candidates SET review_priority=10 WHERE id='PRO-0074'")
        c.execute("UPDATE prospect_candidates SET review_priority=99 WHERE id='PRO-0075'")
        c.commit()
        self.assertEqual(Q._eligible(c)[0]["id"],"PRO-0074")
        c.execute("UPDATE prospect_candidates SET next_contact_review_at='2026-10-01 08:00:00' WHERE id='PRO-0075'")
        c.commit()
        self.assertEqual(Q._eligible(c)[0]["id"],"PRO-0075")
        c.close()

    def test_absent_hold_review_date_requires_planning_not_more_search(self):
        c=db.get_conn(self.path)
        c.execute("UPDATE prospect_candidates SET next_contact_review_at=NULL WHERE id='PRO-0074'")
        c.commit()
        self.assertNotIn("PRO-0074",[p["id"] for p in Q._eligible(c)])
        self.assertEqual(Q.run_once(limit=1,searcher=self._search)["processed"],1)
        self.assertEqual(self.calls,2)
        c.close()

    def test_due_date_alone_never_restarts_unchanged_gap(self):
        Q.run_once(limit=1,searcher=lambda q,limit=5: [])
        c=db.get_conn(self.path)
        previous=c.execute(
            "SELECT created_at FROM qg13_held_research_runs WHERE candidate_id='PRO-0074'"
        ).fetchone()[0]
        due=(dt.datetime.fromisoformat(previous)+dt.timedelta(days=15)).strftime("%Y-%m-%d %H:%M:%S")
        c.execute(
            "UPDATE prospect_candidates SET next_contact_review_at=?,contact_research_attempts=1 WHERE id='PRO-0074'",
            (due,),
        )
        c.commit()
        later=dt.datetime.fromisoformat(previous).replace(tzinfo=Q.TZ)+dt.timedelta(days=16)
        self.assertTrue(Q._review_due(
            dict(c.execute("SELECT * FROM prospect_candidates WHERE id='PRO-0074'").fetchone()),later))
        self.assertNotIn("PRO-0074",[p["id"] for p in Q._eligible(c,as_of=later)])
        c.close()

    def test_changed_qualification_state_can_reopen_after_cooldown(self):
        Q.run_once(limit=1,searcher=lambda q,limit=5: [])
        c=db.get_conn(self.path)
        due=(dt.datetime.now(Q.TZ)-dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        c.execute("UPDATE prospect_candidates SET next_contact_review_at=? WHERE id='PRO-0075'",(due,))
        c.commit();c.close()
        Q.run_once(limit=1,searcher=lambda q,limit=5: [])
        c=db.get_conn(self.path)
        previous=c.execute(
            "SELECT created_at FROM qg13_held_research_runs WHERE candidate_id='PRO-0075'"
        ).fetchone()
        self.assertIsNotNone(previous)
        c.execute("UPDATE prospect_candidates SET country_validation_status='confirmed' WHERE id='PRO-0075'")
        c.commit()
        later=dt.datetime.fromisoformat(previous["created_at"]).replace(tzinfo=Q.TZ)+dt.timedelta(days=16)
        self.assertIn("PRO-0075",[p["id"] for p in Q._eligible(c,as_of=later)])
        c.close()

    def test_duplicate_page_row_does_not_unlock_repeat_search(self):
        Q.run_once(limit=1,searcher=lambda q,limit=5: [])
        c=db.get_conn(self.path)
        original=c.execute(
            """SELECT source_url,raw_text FROM prospect_evidence
               WHERE candidate_id='PRO-0074' AND evidence_type='website_page' LIMIT 1"""
        ).fetchone()
        stamp=(dt.datetime.now(Q.TZ)+dt.timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        c.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('EV-DUPLICATE-PAGE','PRO-0074','website_page',?,?,?)""",
            (original["source_url"],original["raw_text"],stamp),
        )
        c.commit()
        later=dt.datetime.now(Q.TZ)+dt.timedelta(days=16)
        self.assertNotIn("PRO-0074",[p["id"] for p in Q._eligible(c,as_of=later)])
        c.close()

    def test_source_unavailable_does_not_bypass_material_change_gate(self):
        def broken(*args,**kwargs):
            raise RuntimeError("network outage")
        Q.run_once(limit=1,searcher=broken)
        c=db.get_conn(self.path)
        previous=c.execute(
            "SELECT created_at FROM qg13_held_research_runs WHERE candidate_id='PRO-0074'"
        ).fetchone()[0]
        later=dt.datetime.fromisoformat(previous).replace(tzinfo=Q.TZ)+dt.timedelta(days=16)
        self.assertNotIn("PRO-0074",[p["id"] for p in Q._eligible(c,as_of=later)])
        c.close()

    def test_shared_identity_risk_blocks_held_platform_candidate(self):
        c=db.get_conn(self.path)
        stamp=db.now_str()
        c.execute(
            """INSERT INTO prospect_candidates(
               id,company_name,country,domain,website,buyer_fit,
               country_validation_status,discovery_status,contact_research_status,
               contact_research_attempts,contact_research_outcome,next_contact_review_at,
               created_at,updated_at)
               VALUES('PRO-Q13-PORTAL','Dataforthai','Thailand','dataforthai.com',
               'https://dataforthai.com/','target_buyer','confirmed','on_hold',
               'review_triaged',2,'relevant_no_verified_contact',
               '2026-11-25 05:00:00',?,?)""",(stamp,stamp),
        )
        c.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('EV-Q13-PORTAL','PRO-Q13-PORTAL','website_page',
               'https://dataforthai.com/','Official company page content for the identity gate test.',?)""",
            (stamp,),
        )
        c.commit()
        self.assertNotIn("PRO-Q13-PORTAL",[p["id"] for p in Q._eligible(c)])
        c.close()

    def test_legacy_run_table_migrates_snapshot_columns_without_resetting_rows(self):
        c=db.get_conn(self.path)
        c.execute(
            """CREATE TABLE qg13_held_research_runs(
               id TEXT PRIMARY KEY,candidate_id TEXT NOT NULL,gap_type TEXT NOT NULL,
               status TEXT NOT NULL,queries_json TEXT NOT NULL,query_count INTEGER NOT NULL,
               result_count INTEGER NOT NULL DEFAULT 0,new_hints INTEGER NOT NULL DEFAULT 0,
               error TEXT,created_at TEXT NOT NULL,finished_at TEXT)"""
        )
        c.execute(
            """INSERT INTO qg13_held_research_runs(
               id,candidate_id,gap_type,status,queries_json,query_count,created_at)
               VALUES('RUN-LEGACY','PRO-0074','official_contact_source',
                      'completed','[]',0,'2026-10-01 00:00:00')"""
        )
        c.commit();c.close()
        out=Q.run_once(limit=1,searcher=lambda q,limit=5: [])
        self.assertEqual(out["processed"],1)
        c=db.get_conn(self.path)
        columns={r["name"] for r in c.execute("PRAGMA table_info(qg13_held_research_runs)")}
        self.assertIn("candidate_state_hash",columns)
        self.assertIn("material_evidence_keys_json",columns)
        legacy=c.execute(
            "SELECT status,created_at FROM qg13_held_research_runs WHERE id='RUN-LEGACY'"
        ).fetchone()
        self.assertEqual(legacy["status"],"completed")
        self.assertEqual(legacy["created_at"],"2026-10-01 00:00:00")
        c.close()

    def test_untrusted_self_published_profile_never_upgrades_contact(self):
        candidate={"company_name":"Thaipigment","domain":"thaipigment.example",
                   "website":"https://thaipigment.example"}
        hit=Q._accept(candidate,{
            "url":"https://someone.wixsite.com/thaipigment/contact",
            "title":"Thaipigment - About Us",
            "description":"Thaipigment color company.",
        })
        self.assertEqual(hit["source_class"],"company_self_published_officiality_unproven")
        self.assertTrue(hit["evidence_not_usable_to_release_hold"])
        self.assertTrue(hit["not_contact_authority"])

    def test_navigation_header_is_not_a_company_to_spend_search_budget_on(self):
        c=db.get_conn(self.path)
        stamp=db.now_str()
        c.execute(
            """INSERT INTO prospect_candidates(
              id,company_name,country,domain,website,buyer_fit,
              country_validation_status,discovery_status,contact_research_status,
              contact_research_attempts,contact_research_outcome,
              created_at,updated_at)
              VALUES('PRO-Q13-SEO','Search News Contact Welcome Plastic Seller',
              'Thailand','plasticseller.example','https://plasticseller.example',
              'target_buyer','confirmed','on_hold','review_triaged',2,
              'relevant_no_verified_contact',?,?)""",
            (stamp,stamp),
        )
        c.execute(
            """INSERT INTO prospect_evidence(id,candidate_id,evidence_type,
               source_url,raw_text,created_at)
               VALUES('PEV-Q13-SEO','PRO-Q13-SEO','website_page',
               'https://plasticseller.example',
               'Search News Contact Welcome Plastic Seller plastics additives company',?)""",
            (stamp,),
        )
        self.assertNotIn("PRO-Q13-SEO",[p["id"] for p in Q._eligible(c)])
        c.close()


if __name__=="__main__":
    unittest.main()
