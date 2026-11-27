"""QG12 first-party mail source acceptance and strict hold protection."""
import os
import tempfile
import unittest
from unittest import mock

import db
import qg12_candidate_conversion as Q


class QG12Tests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=os.path.join(self.temp.name,"crm.db")
        self.patch=mock.patch.object(Q,"get_conn",side_effect=lambda:db.get_conn(self.path))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.c=db.get_conn(self.path)
        db.init_db(self.c)
        self.addCleanup(self.c.close)
        now=db.now_str()
        for id,name,domain in (
            ("PRO-Q12-A","Merick Polymers","merickpolymers.example"),
            ("PRO-Q12-B","Thaipigment","thaipigment.example"),
        ):
            self.c.execute(
                """INSERT INTO prospect_candidates(
                   id,company_name,country,domain,website,
                   buyer_fit,country_validation_status,
                   discovery_status,contact_research_attempts,
                   contact_research_status,contact_research_outcome,
                   next_contact_review_at,hold_reason,created_at,updated_at)
                   VALUES(?,?,'Thailand',?,?,'target_buyer','confirmed',
                          'on_hold',2,'review_triaged','relevant_no_verified_contact',
                          '2026-11-25 05:00:00','safe contact missing',?,?)""",
                (id,name,domain,'https://'+domain,now,now),
            )
        self.c.execute(
            """INSERT INTO prospect_evidence(id,candidate_id,evidence_type,
               source_url,raw_text,created_at)
               VALUES('E-Q12-A','PRO-Q12-A','website_page',
                      'https://merickpolymers.example/',
                      'Official source: technicalsales@merickpolymers.example and support9@merickpolymers.example. We make polymer compounds and plastic masterbatch for industrial clients.',?)""",
            (now,),
        )
        self.c.execute(
            """INSERT INTO prospect_evidence(id,candidate_id,evidence_type,
               source_url,raw_text,created_at)
               VALUES('E-Q12-B','PRO-Q12-B','website_page',
                      'https://thaipigment.example/contact',
                      'Our masterbatch factory contact email thaipigment@gmail.com for pigment orders and enquiries.',?)""",
            (now,),
        )
        for contact_id,candidate,email,url,conf in (
            ("C-Q12-A","PRO-Q12-A","technicalsales@merickpolymers.example",
             "https://merickpolymers.example/",0.7),
            ("C-Q12-S","PRO-Q12-A","support9@merickpolymers.example",
             "https://merickpolymers.example/",0.7),
            ("C-Q12-B","PRO-Q12-B","thaipigment@gmail.com",
             "https://thaipigment.example/contact",0.55),
        ):
            self.c.execute(
                """INSERT INTO prospect_contacts(
                   id,candidate_id,email,role_type,is_gateway,source_type,
                   source_url,verification_status,confidence,created_at,updated_at)
                   VALUES(?, ?,?, 'unknown',0,'company_contact_page',?,
                          'likely',?,?,?)""",
                (contact_id,candidate,email,url,conf,now,now),
            )
        self.c.commit()

    def test_strict_source_proof_accepts_gateway_but_never_releases_hold(self):
        result=Q.run_once(limit=3)
        self.assertEqual(result["processed"],3)
        self.assertEqual(result["provider_calls"],0)
        self.assertEqual(result["website_fetches"],0)
        c=db.get_conn(self.path)
        matched=c.execute(
            "SELECT verification_status,is_gateway,role_type FROM prospect_contacts WHERE id='C-Q12-A'"
        ).fetchone()
        self.assertEqual(matched["verification_status"],"accepted")
        self.assertEqual(matched["is_gateway"],1)
        self.assertEqual(matched["role_type"],"unknown")
        self.assertEqual(c.execute("SELECT verification_status FROM prospect_contacts WHERE id='C-Q12-B'").fetchone()[0],"likely")
        self.assertEqual(c.execute("SELECT verification_status FROM prospect_contacts WHERE id='C-Q12-S'").fetchone()[0],"likely")
        for row in c.execute("SELECT discovery_status,contact_research_attempts,next_contact_review_at FROM prospect_candidates"):
            self.assertEqual(row["discovery_status"],"on_hold")
            self.assertEqual(row["contact_research_attempts"],2)
            self.assertEqual(row["next_contact_review_at"],"2026-11-25 05:00:00")
        self.assertEqual(c.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        c.close()

    def test_second_cycle_identical_pages_costs_nothing(self):
        Q.run_once(limit=3)
        after=Q.run_once(limit=3)
        self.assertEqual(after["processed"],0)
        c=db.get_conn(self.path)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM qg12_contact_attestations").fetchone()[0],3)
        c.close()

    def test_suspicious_or_unlisted_email_not_accepted(self):
        c=db.get_conn(self.path)
        c.execute("UPDATE prospect_contacts SET email='sales@another.example' WHERE id='C-Q12-A'")
        c.commit();c.close()
        Q.run_once(limit=3)
        c=db.get_conn(self.path)
        self.assertEqual(c.execute("SELECT verification_status FROM prospect_contacts WHERE id='C-Q12-A'").fetchone()[0],"likely")
        self.assertEqual(c.execute("SELECT status FROM qg12_contact_attestations WHERE contact_id='C-Q12-A'").fetchone()[0],"not_in_official_page")
        c.close()

    def test_previous_rejection_cannot_be_overridden(self):
        c=db.get_conn(self.path)
        c.execute("UPDATE prospect_contacts SET verification_status='rejected' WHERE id='C-Q12-A'")
        c.commit();c.close()
        Q.run_once(limit=3)
        c=db.get_conn(self.path)
        self.assertEqual(c.execute("SELECT verification_status FROM prospect_contacts WHERE id='C-Q12-A'").fetchone()[0],"rejected")
        c.close()

    def test_no_official_first_party_page_no_acceptance(self):
        c=db.get_conn(self.path)
        c.execute("UPDATE prospect_evidence SET source_url='https://thirdparty.example/page' WHERE id='E-Q12-A'")
        c.commit();c.close()
        result=Q.run_once(limit=3)
        self.assertFalse(any(x["auto_gateway_accepted"] for x in result["results"]))
        c=db.get_conn(self.path)
        self.assertEqual(c.execute("SELECT verification_status FROM prospect_contacts WHERE id='C-Q12-A'").fetchone()[0],"likely")
        c.close()

    def test_platform_identity_is_not_contact_attested(self):
        now=db.now_str()
        self.c.execute(
            """INSERT INTO prospect_candidates(
               id,company_name,country,domain,website,buyer_fit,
               country_validation_status,discovery_status,contact_research_attempts,
               created_at,updated_at)
               VALUES('PRO-Q12-PORTAL','Dataforthai','Thailand','dataforthai.com',
                      'https://dataforthai.com/','target_buyer','confirmed',
                      'discovered',0,?,?)""",(now,now),
        )
        self.c.commit()
        self.assertNotIn("PRO-Q12-PORTAL",[p["id"] for p in Q._candidates(self.c)])


if __name__=="__main__":
    unittest.main()
