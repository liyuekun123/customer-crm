"""Synthetic-only acceptance and non-repetition of material contact-hold release."""
from __future__ import annotations
import datetime as dt
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import db
import prospect_held_verified_contact_reassessment as R

DOMAIN="atlas-compounds.example"
URL="https://"+DOMAIN+"/contact"
EMAIL="info@"+DOMAIN


class HeldVerifiedReassessmentTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="held-reassess-fake-")
        self.addCleanup(self.tmp.cleanup)
        self.path=os.path.join(self.tmp.name,"synthetic.db")
        self.conn=db.get_conn(self.path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.hold=(dt.datetime.now()-dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        self.accepted=db.now_str()
        next_due=(dt.datetime.now()+dt.timedelta(days=29)).strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """INSERT INTO prospect_candidates(
             id,company_name,normalized_name,country,target_country,
             country_validation_status,website,domain,company_type,buyer_fit,
             review_priority,discovery_status,contact_research_outcome,hold_reason,
             contact_research_attempts,next_contact_review_at,last_contact_research_at,
             created_at,updated_at)
             VALUES('PRO-FICTION','Atlas Polymer Compounding Ltd',
              'atlas polymer compounding ltd','Thailand','Thailand',
              'confirmed',?,?,'manufacturer','target_buyer',75,
              'on_hold','relevant_no_verified_contact','contact unavailable',
              2,?,?,?,?)""",
            ("https://"+DOMAIN+"/",DOMAIN,next_due,self.hold,self.hold,self.hold),
        )
        self.page=("Atlas Polymer Compounding Ltd makes PP and PE masterbatch. "*5
                   +"Contact our general information desk at "+EMAIL+" for business requests.")
        self.conn.execute(
            """INSERT INTO prospect_evidence(
             id,candidate_id,evidence_type,source_url,raw_text,created_at)
             VALUES('PEV-FICTION','PRO-FICTION','website_page',?,?,?)""",
            (URL,self.page,self.accepted),
        )
        self.conn.execute(
            """INSERT INTO prospect_contacts(
             id,candidate_id,email,role_type,is_gateway,source_type,source_url,
             verification_status,source_text,created_at,updated_at)
             VALUES('PCO-FICTION','PRO-FICTION',?,'general',1,
              'company_contact_page',?,'accepted',?,?,?)""",
            (EMAIL,URL,self.page,self.hold,self.accepted),
        )
        self.conn.commit()
        x=patch.object(R,"get_conn",side_effect=lambda:db.get_conn(self.path))
        y=patch.object(R.SCOPE,"active_company",return_value="LANJING")
        x.start();y.start();self.addCleanup(x.stop);self.addCleanup(y.stop)

    def status(self):
        return dict(self.conn.execute(
            "SELECT * FROM prospect_candidates WHERE id='PRO-FICTION'"
        ).fetchone())

    def test_sales_referral_never_recovers_or_releases_hold(self):
        self.conn.execute("UPDATE prospect_contacts SET role_type='sales_referral',email=? WHERE id='PCO-FICTION'",("sales@"+DOMAIN,))
        self.conn.execute("UPDATE prospect_evidence SET raw_text=?",(self.page.replace(EMAIL,"sales@"+DOMAIN),))
        self.conn.commit()
        self.assertEqual(R.report(self.conn)["ready_to_reassess"],0)

    def test_resume_only_verified_contact_gap_no_outbound_or_budget_reset(self):
        self.assertEqual(R.report(self.conn)["ready_to_reassess"],1)
        a=R.run_once(limit=1)
        self.assertEqual(a["processed"],1)
        self.assertTrue(a["no_outbound"])
        self.assertEqual(a["website_requests"],0)
        p=self.status()
        self.assertEqual(p["discovery_status"],"discovered")
        self.assertEqual(p["contact_research_outcome"],"verified_official_contact_reassessment")
        self.assertIsNone(p["hold_reason"])
        self.assertIsNone(p["next_contact_review_at"])
        self.assertEqual(p["contact_research_attempts"],2)
        self.assertEqual(p["last_contact_research_at"],self.hold)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],0)
        self.assertEqual(R.run_once()["processed"],0)
        count=self.conn.execute(
            "SELECT COUNT(*) FROM change_log WHERE actor=? AND entity_id='PRO-FICTION'",
            (R.ACTOR,),
        ).fetchone()[0]
        self.assertGreaterEqual(count,2)

    def test_no_release_without_new_accepted_contact_or_confirmed_country(self):
        changes=[
            ("UPDATE prospect_contacts SET updated_at=? WHERE id='PCO-FICTION'",
             (self.hold,)),
            ("UPDATE prospect_contacts SET verification_status='likely' WHERE id='PCO-FICTION'",()),
            ("UPDATE prospect_candidates SET country_validation_status='likely' WHERE id='PRO-FICTION'",()),
            ("UPDATE prospect_candidates SET buyer_fit='unknown' WHERE id='PRO-FICTION'",()),
            ("UPDATE prospect_candidates SET contact_research_outcome='wa_lookup_retry' WHERE id='PRO-FICTION'",()),
            ("UPDATE prospect_candidates SET discovery_status='rejected' WHERE id='PRO-FICTION'",()),
        ]
        for sql,args in changes:
            with self.subTest(sql=sql):
                self.conn.execute("SAVEPOINT forbid")
                self.conn.execute(sql,args)
                self.assertIsNone(R._proof(self.conn,self.status()))
                self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)
                self.conn.execute("ROLLBACK TO forbid")
                self.conn.execute("RELEASE forbid")

    def test_offsite_or_stale_or_unpublished_email_cannot_release(self):
        for typ,url,copy,created in [
            ("website_page","https://other.example/contact",self.page,self.accepted),
            ("web_search_result",URL,self.page,self.accepted),
            ("website_page",URL,self.page.replace(EMAIL,"other@"+DOMAIN),self.accepted),
            ("website_page",URL,self.page.replace(EMAIL,"x"+EMAIL),self.accepted),
            ("website_page",URL,self.page,"2024-01-01 00:00:00"),
        ]:
            with self.subTest(typ=typ,url=url):
                self.conn.execute("SAVEPOINT forbid")
                self.conn.execute(
                    "UPDATE prospect_evidence SET evidence_type=?,source_url=?,raw_text=?,created_at=? WHERE id='PEV-FICTION'",
                    (typ,url,copy,created),
                )
                self.assertIsNone(R._proof(self.conn,self.status()))
                self.conn.execute("ROLLBACK TO forbid")
                self.conn.execute("RELEASE forbid")


if __name__=="__main__":
    unittest.main()
