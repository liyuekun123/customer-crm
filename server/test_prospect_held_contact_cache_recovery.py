"""Mock-only test: offline contact evidence, no real company requests."""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import db
import prospect_held_contact_cache_recovery as REC
import prospect_website_research as WEB

DOMAIN = "northstarpolymer.com"  # Synthetic fixture. Never fetched.
URL = "https://" + DOMAIN + "/contact"
EMAIL = "info@" + DOMAIN


class OfflineHeldContactTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "crm.db")
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.proof_text = ("Northstar Compounding Manufacturing Ltd makes "
                           "PP and PE polymer compounds. " * 5
                           + "Contact our general information desk at " + EMAIL
                           + " for business inquiries.")
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,country,target_country,
                 country_validation_status,website,domain,company_type,
                 buyer_fit,review_priority,discovery_status,contact_research_outcome,
                 hold_reason,contact_research_attempts,next_contact_review_at,
                 created_at,updated_at)
               VALUES('PRO-TEST','Northstar Compounding Manufacturing Ltd',
                      'northstar compounding manufacturing ltd','Thailand','Thailand',
                      'confirmed',?,?, 'manufacturer','target_buyer',60,
                      'on_hold','relevant_no_verified_contact','held for no contact',2,
                      '2026-12-01 00:00:00',?,?)""",
            ("https://" + DOMAIN + "/", DOMAIN, now, now),
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('PEV-TEST','PRO-TEST','website_page',?,?,?)""",
            (URL, self.proof_text, now),
        )
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,role_type,email,is_gateway,confidence,
                 source_type,source_url,source_text,verification_status,
                 created_at,updated_at)
               VALUES('PEC-TEST','PRO-TEST','general',?,1,.7,
                      'company_contact_page',?,'Old first 500 chars',
                      'likely',?,?)""",
            (EMAIL,URL,now,now),
        )
        self.conn.commit()
        self.mock_db = patch.object(REC, "get_conn",
                                    side_effect=lambda: db.get_conn(self.path))
        self.mock_company = patch.object(REC.SCOPE,"active_company",
                                          return_value="LANJING")
        self.mock_db.start(); self.addCleanup(self.mock_db.stop)
        self.mock_company.start(); self.addCleanup(self.mock_company.stop)

    def _status(self):
        return self.conn.execute(
            "SELECT verification_status FROM prospect_contacts WHERE id='PEC-TEST'"
        ).fetchone()[0]

    def test_sales_referral_never_recovers_or_releases_hold(self):
        self.conn.execute("UPDATE prospect_contacts SET role_type='sales_referral',email=? WHERE id='PEC-TEST'",("sales@"+DOMAIN,))
        self.conn.execute("UPDATE prospect_evidence SET raw_text=?",(self.proof_text.replace(EMAIL,"sales@"+DOMAIN),))
        self.conn.commit()
        self.assertEqual(len(REC._eligible(self.conn)),0)

    def test_reconcile_official_exact_page_once_and_never_release_hold(self):
        self.assertEqual(len(REC._eligible(self.conn)),1)
        out=REC.run_once()
        self.assertEqual(out["processed"],1)
        self.assertEqual(out["website_requests"],0)
        self.assertEqual(out["provider_calls"],0)
        self.assertTrue(out["no_outbound"])
        self.assertTrue(out["no_hold_release"])
        self.assertEqual(self._status(),"accepted")
        self.assertIn(EMAIL,self.conn.execute(
            "SELECT source_text FROM prospect_contacts WHERE id='PEC-TEST'"
        ).fetchone()[0])
        candidate=self.conn.execute(
            """SELECT discovery_status,contact_research_outcome,hold_reason,
                      contact_research_attempts,next_contact_review_at,
                      crm_customer_id FROM prospect_candidates WHERE id='PRO-TEST'"""
        ).fetchone()
        self.assertEqual(tuple(candidate),
                         ("on_hold","relevant_no_verified_contact",
                          "held for no contact",2,"2026-12-01 00:00:00",None))
        for table in ("customers","email_outbox"):
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM "+table).fetchone()[0],0)
        self.assertEqual(REC.report(self.conn)["recovered_contacts"],1)
        self.assertEqual(REC.run_once()["processed"],0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM prospect_held_contact_cache_recoveries"
        ).fetchone()[0],1)

    def test_fail_closed_without_first_party_page_or_original_mailbox(self):
        for typ,url,raw in (
            ("web_search_result",URL,self.proof_text),
            ("website_page","https://thirdparty.org/contact",self.proof_text),
            ("website_page",URL,self.proof_text.replace(EMAIL,"others@"+DOMAIN)),
            ("website_page",URL,self.proof_text.replace(EMAIL,"x"+EMAIL)),
        ):
            with self.subTest(typ=typ,url=url,raw=raw[-48:]):
                self.conn.execute(
                    "UPDATE prospect_evidence SET evidence_type=?,source_url=?,raw_text=? WHERE id='PEV-TEST'",
                    (typ,url,raw),
                )
                self.conn.commit()
                self.assertEqual(REC.run_once()["processed"],0)
                self.assertEqual(self._status(),"likely")

    def test_rejected_contact_and_country_unverified_never_recovered(self):
        for status,country in (("rejected","confirmed"),("stale","confirmed"),
                               ("likely","likely")):
            with self.subTest(status=status,country=country):
                self.conn.execute(
                    "UPDATE prospect_contacts SET verification_status=? WHERE id='PEC-TEST'",
                    (status,),
                )
                self.conn.execute(
                    "UPDATE prospect_candidates SET country_validation_status=? WHERE id='PRO-TEST'",
                    (country,),
                )
                self.conn.commit()
                self.assertEqual(REC.run_once()["processed"],0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM customers"
        ).fetchone()[0],0)

    def test_candidate_hold_type_and_off_domain_email_are_not_bypassed(self):
        self.conn.execute(
            "UPDATE prospect_candidates SET contact_research_outcome='provider_retry' WHERE id='PRO-TEST'"
        )
        self.conn.commit()
        self.assertEqual(REC.run_once()["processed"],0)
        self.conn.execute(
            "UPDATE prospect_candidates SET contact_research_outcome='relevant_no_verified_contact' WHERE id='PRO-TEST'"
        )
        self.conn.execute(
            "UPDATE prospect_contacts SET email='sales@external.org' WHERE id='PEC-TEST'"
        )
        self.conn.commit()
        self.assertEqual(REC.run_once()["processed"],0)

    def test_stale_or_future_untrusted_page_is_not_proof(self):
        for date in ("2025-01-01 00:00:00","2099-01-01 00:00:00"):
            self.conn.execute(
                "UPDATE prospect_evidence SET created_at=? WHERE id='PEV-TEST'",
                (date,),
            )
            self.conn.commit()
            self.assertEqual(REC.run_once()["processed"],0)

    def test_new_research_saves_email_section_not_truncated_page_start(self):
        padding="Filler text company overview. " * 35
        body=padding+" General inquiries: "+EMAIL+" provides general inquiries."
        page={"url":URL,"page_type":"contact","text":body,"links":[]}
        hit=next(c for c in WEB._contact_candidates(page)
                 if c.get("email")==EMAIL)
        self.assertIn(EMAIL,hit["source_text"])
        self.assertNotIn(EMAIL,body[:500])
        mailto={"url":URL,"page_type":"contact",
                "text":"Write to our company.",
                "links":[("mailto:"+EMAIL,"Contact Us")]}
        contact=next(c for c in WEB._contact_candidates(mailto)
                     if c.get("email")==EMAIL)
        self.assertIn("mailto:"+EMAIL,contact["source_text"])


if __name__=="__main__":
    unittest.main()
