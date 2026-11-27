"""QG-08: grounded AI results route to *research only* with no sales bypass."""
import datetime as dt
import json
import sqlite3
import unittest
from unittest import mock

import db
import qg07_ai_review as QG07AI
import qg07_commercial_review as QG07
import qg08_ai_followup as Q8
import agent_work_service as AWS


class QG08Tests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        db.init_db(self.c)
        self.addCleanup(self.c.close)
        self.now=dt.datetime(2026,10,26,9,0)
        stamp="2026-10-25 20:00:00"
        self.c.execute(
            """INSERT INTO prospect_candidates(
               id,company_name,country,domain,website,
               country_validation_status,buyer_fit,discovery_status,
               contact_research_attempts,last_contact_research_at,
               created_at,updated_at)
               VALUES('PRO-Q8','Polymer Distributor Ltd','Italy','polymer.example',
                      'https://polymer.example','confirmed','target_buyer',
                      'discovered',1,'2026-10-25 06:00:00',?,?)""",(stamp,stamp)
        )
        self.c.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('EV-Q8','PRO-Q8','website_page',
                 'https://polymer.example/products',
                 'Official plastics masterbatch distribution business',?)""",(stamp,)
        )
        self.c.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,email,source_url,source_type,role_type,
                 is_gateway,verification_status,created_at,updated_at)
               VALUES('CON-Q8','PRO-Q8','info@polymer.example',
                 'https://polymer.example/contact','company_contact_page',
                 'general',1,'accepted',?,?)""",(stamp,stamp)
        )
        self.c.execute(QG07AI.DDL)
        self.c.commit()

    def prospect(self):
        return dict(self.c.execute(
            "SELECT * FROM prospect_candidates WHERE id='PRO-Q8'").fetchone())

    def ai(self,*,decision="category_worth_researching",confidence=0.99,
           status="completed",finished_at="2026-10-26 08:00:00",refs=True):
        fingerprint=QG07.preflight(self.c,"PRO-Q8")["review_hash"]
        self.c.execute(
            """INSERT OR REPLACE INTO qg07_ai_reviews(
               id,candidate_id,review_hash,status,attempts,decision,confidence,
               evidence_refs_json,started_at,finished_at,updated_at)
               VALUES('AI-Q8','PRO-Q8',?, ?,1,?, ?,?,?,?,?)""",
            (fingerprint,status,decision,confidence,
             json.dumps([{"source_url":"https://polymer.example/products",
                "excerpt":"Official plastics masterbatch distribution business"}] if refs else []),
             finished_at,finished_at,finished_at)
        )
        self.c.commit()
        return fingerprint

    def test_positive_evidence_routes_category_review_to_safe_research(self):
        hash_=self.ai()
        p=self.prospect()
        x=Q8.decision(self.c,p,"category_review",now=self.now)
        self.assertTrue(x["research_only"])
        self.assertEqual(x["state"],"deep_research")
        self.assertEqual(x["evidence_hash"],hash_)
        # The current accepted first-party business email already satisfies
        # contact research. A stale AI suggestion cannot re-fetch it again.
        self.assertFalse(Q8.recheck_research(self.c,p["id"],hash_))
        self.assertEqual(Q8.plan(self.c,[dict(p,agent_state="category_review")],
                   now=self.now)[0]["agent_state"],"deep_research")
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_existing_gateway_keeps_its_original_promotion_gates(self):
        self.ai()
        x=Q8.decision(self.c,self.prospect(),"gateway",now=self.now)
        self.assertEqual(x["state"],"gateway")
        self.assertFalse(x["research_only"])

    def test_provider_uncertainty_or_false_quote_does_not_start_research(self):
        self.ai(status="needs_human",confidence=0.43)
        x=Q8.decision(self.c,self.prospect(),"category_review",now=self.now)
        self.assertEqual(x["state"],"category_review")
        self.assertFalse(x["research_only"])

    def test_research_budget_and_cooldown_are_not_reset(self):
        self.ai()
        self.c.execute("UPDATE prospect_candidates SET contact_research_attempts=2")
        x=Q8.decision(self.c,self.prospect(),"category_review",now=self.now)
        self.assertFalse(x["research_only"])
        self.c.execute(
            "UPDATE prospect_candidates SET contact_research_attempts=1,last_contact_research_at='2026-10-26 08:45:00'"
        )
        x=Q8.decision(self.c,self.prospect(),"category_review",now=self.now)
        self.assertFalse(x["research_only"])
        self.assertIn("冷却",x["next_action"])
        self.c.execute("UPDATE prospect_candidates SET discovery_status='on_hold'")
        x=Q8.decision(self.c,self.prospect(),"category_review",now=self.now)
        self.assertFalse(x["research_only"])

    def test_nonbuyer_only_deprioritized_temporarily_without_db_update(self):
        self.ai(decision="not_priority_now",confidence=0.94)
        before=self.c.total_changes
        x=Q8.decision(self.c,self.prospect(),"gateway",now=self.now)
        self.assertEqual(x["state"],"review")
        self.assertEqual(self.c.total_changes,before)
        later=Q8.decision(self.c,self.prospect(),"gateway",
                         now=self.now+dt.timedelta(days=8))
        self.assertEqual(later["state"],"gateway")

    def test_changed_official_evidence_invalidates_old_ai_advice(self):
        hash_=self.ai()
        self.c.execute(
            "UPDATE prospect_evidence SET raw_text=raw_text||' revision' WHERE id='EV-Q8'")
        x=Q8.decision(self.c,self.prospect(),"category_review",now=self.now)
        self.assertFalse(x["research_only"])
        self.assertFalse(Q8.recheck_research(self.c,"PRO-Q8",hash_))

    def test_identity_page_title_cannot_trigger_ai_research(self):
        self.c.execute(
            "UPDATE prospect_candidates SET company_name=? WHERE id='PRO-Q8'",
            ("Search News Contact Welcome VJCHEM Group JSC",),
        )
        self.c.commit()
        self.ai()
        x=Q8.decision(self.c,self.prospect(),"category_review",now=self.now)
        self.assertFalse(x["research_only"])
        self.assertEqual(x["source"],"existing_agent_gate")

    def test_research_only_agent_call_never_auto_promotes(self):
        self.ai()
        p=self.prospect()
        with (
            mock.patch.object(AWS,"get_conn",return_value=self.c),
            mock.patch.object(Q8,"recheck_research",return_value=True),
            mock.patch.object(AWS,"_research",return_value={"state_after":"gateway"}) as research,
            mock.patch.object(AWS,"_promote",side_effect=AssertionError("promotion bypass")),
        ):
            result=AWS.process_one({
                "source_ref":p["id"],"state":"deep_research",
                "qg08_research_only":True,
                "qg08_evidence_hash":QG07.preflight(self.c,p["id"])["review_hash"],
            })
            self.assertTrue(result["qg08_research_only"])
            self.assertFalse(result["promoted"])
            self.assertFalse(result["created_outbox"])
            research.assert_called_once()


if __name__=="__main__":
    unittest.main()
