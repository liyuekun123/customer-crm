"""Offline synthetic tests: cached official mailboxes, zero network and zero sends."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import db
import prospect_cached_official_mailbox_service as INGEST

DOMAIN="synthetic-compound.example"
EMAIL="sales@"+DOMAIN
URL="https://"+DOMAIN+"/contact"


class CachedMailboxIngestTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="test-official-mailbox-")
        self.addCleanup(self.temp.cleanup)
        self.path=os.path.join(self.temp.name,"test.db")
        self.conn=db.get_conn(self.path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates(
               id,company_name,country,domain,website,buyer_fit,
               country_validation_status,discovery_status,
               contact_research_outcome,contact_research_attempts,review_priority,
               created_at,updated_at)
               VALUES('PRO-FAKE','Synthetic Compounding Ltd','Thailand',
               ?,?,'target_buyer','confirmed','on_hold',
               'relevant_no_verified_contact',2,80,?,?)""",
            (DOMAIN,"https://"+DOMAIN+"/",now,now),
        )
        self.page=("Synthetic Compounding Ltd produces PP and PE resin compound "
                   "grades for industrial packaging and construction products. "*4
                   +"Please contact our sales team at "+EMAIL
                   +" for company business inquiries.")
        self.conn.execute(
            """INSERT INTO prospect_evidence(id,candidate_id,evidence_type,
                  source_url,raw_text,created_at)
               VALUES('PEV-FAKE','PRO-FAKE','website_page',?,?,?)""",
            (URL,self.page,now),
        )
        self.conn.commit()
        self.patch_db=patch.object(INGEST,"get_conn",side_effect=lambda:db.get_conn(self.path))
        self.patch_company=patch.object(INGEST.SCOPE,"active_company",return_value="LANJING")
        self.patch_db.start();self.addCleanup(self.patch_db.stop)
        self.patch_company.start();self.addCleanup(self.patch_company.stop)

    def test_ingest_one_likely_contact_preserves_hold_and_never_outbounds(self):
        self.assertEqual(INGEST.report(self.conn)["candidate_count"],1)
        out=INGEST.run_once()
        self.assertEqual(out["created"],1)
        self.assertEqual(out["website_requests"],0)
        self.assertEqual(out["provider_calls"],0)
        self.assertTrue(out["no_hold_release"])
        self.assertTrue(out["no_outbound"])
        row=self.conn.execute("SELECT * FROM prospect_contacts WHERE candidate_id='PRO-FAKE'").fetchone()
        self.assertEqual(row["email"],EMAIL)
        self.assertEqual(row["verification_status"],"likely")
        self.assertTrue(row["is_gateway"])
        self.assertIsNone(row["name"])
        self.assertEqual(row["source_url"],URL)
        self.assertEqual(row["role_type"],"sales_referral")
        state=self.conn.execute(
            "SELECT discovery_status,contact_research_attempts FROM prospect_candidates WHERE id='PRO-FAKE'"
        ).fetchone()
        self.assertEqual(tuple(state),("on_hold",2))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],0)
        self.assertEqual(INGEST.run_once()["created"],0)

    def test_third_party_pages_snippets_off_domain_and_career_pages_rejected(self):
        for ev_type,url,copy in [
            ("web_search_result",URL,self.page),
            ("website_page","https://directory.example/contact",self.page),
            ("website_page","http://"+DOMAIN+"/contact",self.page),
            ("website_page","https://"+DOMAIN+"/careers",self.page),
            ("website_page",URL,self.page.replace(EMAIL,"careers@"+DOMAIN)),
            ("website_page",URL,self.page.replace(EMAIL,"sales@other.example")),
            ("website_page",URL,self.page.replace(EMAIL,"prefix"+EMAIL)),
            ("website_page",URL,"short text "+EMAIL),
        ]:
            with self.subTest(ev_type=ev_type,url=url):
                self.conn.execute(
                    "UPDATE prospect_evidence SET evidence_type=?,source_url=?,raw_text=? "
                    "WHERE id='PEV-FAKE'",(ev_type,url,copy))
                self.conn.commit()
                self.assertEqual(INGEST.run_once()["created"],0)
                self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prospect_contacts").fetchone()[0],0)

    def test_rejected_candidate_and_wrong_country_cannot_mutate(self):
        for status,country in [("rejected","confirmed"),("discovered","likely"),
                               ("on_hold","mismatch")]:
            with self.subTest(status=status,country=country):
                self.conn.execute(
                    "UPDATE prospect_candidates SET discovery_status=?,country_validation_status=? "
                    "WHERE id='PRO-FAKE'",(status,country))
                self.conn.commit()
                self.assertEqual(INGEST.run_once()["created"],0)

    def test_no_new_contact_when_existing_email_is_rejected(self):
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                id,candidate_id,email,source_type,source_url,
                verification_status,created_at,updated_at)
                VALUES('PCO-EXIST','PRO-FAKE',?,'company_contact_page',?,
                       'rejected',?,?)""",(EMAIL,URL,now,now))
        self.conn.commit()
        self.assertEqual(INGEST.run_once()["created"],0)
        self.assertEqual(self.conn.execute(
            "SELECT verification_status FROM prospect_contacts WHERE id='PCO-EXIST'"
        ).fetchone()[0],"rejected")


if __name__=="__main__":
    unittest.main()
