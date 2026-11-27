"""Evidence-only handoff tests on fictional first-party pages.

No network, real prospect data, Provider, customer promotion or email send.
"""
import os
import tempfile
import unittest
from unittest.mock import patch

import agent_work_service as AWS
import db
import prospect_buyer_handoff as HANDOFF
import qg03_development_readiness as QG03


class BuyerContactCommercialHandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=os.path.join(self.temp.name,"handoff.db")
        self.conn=db.get_conn(self.path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.stamp=db.now_str()
        self.cid="PRO-MOCK-BUYER"
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,domain,website,country,country_validation_status,
                 buyer_fit,discovery_status,contact_research_attempts,
                 created_at,updated_at)
               VALUES(?,'Synthetic Polymer Trading GmbH','synthetic-polymer.example',
               'https://synthetic-polymer.example','Germany','confirmed',
               'target_buyer','discovered',1,?,?)""",
            (self.cid,self.stamp,self.stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(
                id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('MOCK-OFFICIAL-PAGE',?,'website_page',
               'https://synthetic-polymer.example/team',?,?)""",
            (self.cid,
             "Synthetic Polymer Trading GmbH supplies polymer processors. "
             "Alice Nguyen · Procurement Manager · alice@synthetic-polymer.example "
             "handles supplier qualification for our distribution business.",self.stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                id,candidate_id,name,job_title,email,source_type,source_url,
                source_text,role_type,verification_status,confidence,
                is_gateway,is_primary,created_at,updated_at)
               VALUES('CONTACT-ALICE',?,'Alice Nguyen','Procurement Manager',
               'alice@synthetic-polymer.example','company_team_page',
               'https://synthetic-polymer.example/team',
               'Alice Nguyen Procurement Manager alice@synthetic-polymer.example',
               'procurement','verified',0.88,0,0,?,?)""",
            (self.cid,self.stamp,self.stamp),
        )
        self.conn.commit()

    def candidate(self):
        return dict(self.conn.execute(
            "SELECT * FROM prospect_candidates WHERE id=?",(self.cid,)
        ).fetchone())

    def buyer(self):
        return dict(self.conn.execute(
            "SELECT * FROM prospect_contacts WHERE id='CONTACT-ALICE'"
        ).fetchone())

    def test_verified_named_buyer_is_queued_without_promotion_or_send(self):
        before=self.conn.total_changes
        proj=HANDOFF.projection(self.conn,self.candidate())
        self.assertEqual(before,self.conn.total_changes)
        self.assertEqual(proj["handoff"],"cached_named_buyer_verification")
        self.assertEqual(proj["cached_verified_named_contacts"],1)
        self.assertEqual(proj["evidence_ids"],["MOCK-OFFICIAL-PAGE"])
        self.assertFalse(proj["promotion_authorized"])
        self.assertFalse(proj["draft_authorized"])
        self.assertFalse(proj["send_authorized"])
        self.assertIn("CONTACT-ALICE",AWS._cached_official_channel_ids(
            self.conn,self.candidate()
        ))
        q=QG03.candidate(self.conn,self.candidate())
        self.assertEqual(q["buyer_contact_handoff"]["cached_verified_named_contacts"],1)
        self.assertEqual(q["official_contacts"],0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox"
        ).fetchone()[0],0)

    def test_exact_saved_page_named_person_autoaccepts_only_contact(self):
        with (
            patch.object(AWS,"get_conn",side_effect=lambda:db.get_conn(self.path)),
            patch.object(AWS.RD,"accept_prospect_contact",
                         side_effect=AssertionError("do not call the human acceptance endpoint")),
            patch.object(AWS,"_research",
                         side_effect=AssertionError("no live research")),
        ):
            accepted=AWS._reuse_discovery_verified_gateway(self.cid)
        self.assertEqual(accepted,["CONTACT-ALICE"])
        contact=self.buyer()
        self.assertEqual(contact["verification_status"],"accepted")
        self.assertEqual(contact["role_type"],"procurement")
        self.assertEqual(contact["is_gateway"],0)
        self.assertIn("MOCK-OFFICIAL-PAGE",contact["verification_reason"])
        self.assertEqual(
            HANDOFF.projection(self.conn,self.candidate())["handoff"],
            "existing_commercial_guard",
        )
        self.assertEqual(
            self.conn.execute("SELECT contact_research_attempts FROM prospect_candidates WHERE id=?",
                              (self.cid,)).fetchone()[0],1
        )
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_holds_country_mismatch_and_ambiguous_source_never_pass(self):
        for field, value in (
            ("discovery_status","on_hold"),
            ("country_validation_status","likely"),
            ("buyer_fit","unknown"),
        ):
            old=self.candidate()[field]
            self.conn.execute(
                f"UPDATE prospect_candidates SET {field}=? WHERE id=?",
                (value,self.cid),
            )
            self.conn.commit()
            self.assertIsNone(HANDOFF.evidence(self.conn,self.candidate(),self.buyer()))
            self.assertEqual(AWS._cached_official_channel_ids(
                self.conn,self.candidate()),[])
            self.conn.execute(
                f"UPDATE prospect_candidates SET {field}=? WHERE id=?",
                (old,self.cid),
            )
            self.conn.commit()
        self.conn.execute(
            """UPDATE prospect_evidence
               SET raw_text='Alice Nguyen Procurement Manager.
                             Bob Smith alice@synthetic-polymer.example
                             and bob@synthetic-polymer.example'
               WHERE id='MOCK-OFFICIAL-PAGE'"""
        )
        self.conn.commit()
        self.assertIsNone(HANDOFF.evidence(self.conn,self.candidate(),self.buyer()))

    def test_department_mailbox_is_not_a_named_procurement_buyer(self):
        self.conn.execute(
            "UPDATE prospect_contacts SET email='purchasing@synthetic-polymer.example'"
            " WHERE id='CONTACT-ALICE'"
        )
        self.conn.execute(
            "UPDATE prospect_evidence SET raw_text=? WHERE id='MOCK-OFFICIAL-PAGE'",
            ("Alice Nguyen Procurement Manager "
             "purchasing@synthetic-polymer.example",),
        )
        self.conn.commit()
        self.assertIsNone(HANDOFF.evidence(self.conn,self.candidate(),self.buyer()))
        self.assertEqual(HANDOFF.projection(self.conn,self.candidate())[
            "cached_verified_named_contacts"],0)

    def test_contact_mapping_never_falls_back_to_wrong_formal_recipient(self):
        self.conn.execute(
            """INSERT INTO customers(id,name,created_at,updated_at)
               VALUES('CUS-MOCK','Synthetic Polymer Trading GmbH',?,?)""",
            (self.stamp,self.stamp),
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,email,notes)
               VALUES('CON-OTHER','CUS-MOCK','Different Recipient',
               'other@synthetic-polymer.example',
               'Prospect PRO-MOCK-BUYER / contact CONTACT-OTHER')""",
        )
        self.conn.commit()
        self.assertIsNone(AWS._formal_contact_for_prospect(
            self.conn,"CUS-MOCK",self.cid,"CONTACT-ALICE"
        ))
        self.assertEqual(AWS._formal_contact_options(
            self.conn,"CUS-MOCK",self.cid,"recommended",None
        ),[])


    def test_generic_gateway_cannot_hide_new_verified_named_person(self):
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,email,source_type,source_url,source_text,
                 role_type,verification_status,confidence,is_gateway,
                 created_at,updated_at)
               VALUES('CONTACT-GENERAL',?,'info@synthetic-polymer.example',
                 'company_contact_page','https://synthetic-polymer.example/contact',
                 'Contact info@synthetic-polymer.example',
                 'general','accepted',0.95,1,?,?)""",
            (self.cid,self.stamp,self.stamp),
        )
        self.conn.commit()
        self.assertEqual(
            HANDOFF.projection(self.conn,self.candidate())["handoff"],
            "cached_named_buyer_verification"
        )
        self.assertEqual(AWS._cached_official_channel_ids(
            self.conn,self.candidate()),["CONTACT-ALICE"])
        q=QG03.candidate(self.conn,self.candidate())
        self.assertEqual(q["official_contacts"],1)
        state=AWS._review_lane({
            **self.candidate(),
            "cached_official_channel_ids":["CONTACT-ALICE"],
            "category_evidence_handoff":"category_evidence_wait",
            "qg03_readiness":q,
        })
        self.assertEqual(state,"cached_channel_verification")
        with patch.object(AWS,"get_conn",side_effect=lambda:db.get_conn(self.path)):
            accepted=AWS._reuse_discovery_verified_gateway(self.cid)
        self.assertEqual(accepted,["CONTACT-ALICE"])
        self.assertEqual(self.conn.execute(
            "SELECT verification_status FROM prospect_contacts WHERE id='CONTACT-GENERAL'"
        ).fetchone()[0],"accepted")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_named_page_proof_priority_respects_human_explicit_primary(self):
        self.conn.execute(
            "UPDATE prospect_contacts SET verification_status='accepted',confidence=0.80"
            " WHERE id='CONTACT-ALICE'"
        )
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                id,candidate_id,name,email,role_type,verification_status,
                confidence,is_primary,source_type,source_url,created_at,updated_at)
               VALUES('CONTACT-NO-PAGE',?,'Barry Example',
               'barry@synthetic-polymer.example','procurement','accepted',
               0.98,0,'company_team_page',
               'https://synthetic-polymer.example/team',?,?)""",
            (self.cid,self.stamp,self.stamp),
        )
        self.conn.commit()
        ordered=AWS._prospect_contact_options(self.conn,self.cid,"recommended")
        self.assertEqual(ordered[0]["id"],"CONTACT-ALICE")
        self.assertTrue(ordered[0]["_official_named_buyer_proof"])
        self.assertFalse(ordered[1]["_official_named_buyer_proof"])
        self.conn.execute(
            "UPDATE prospect_contacts SET is_primary=1 WHERE id='CONTACT-NO-PAGE'"
        )
        self.conn.commit()
        ordered=AWS._prospect_contact_options(self.conn,self.cid,"recommended")
        self.assertEqual(ordered[0]["id"],"CONTACT-NO-PAGE")


if __name__=="__main__":
    unittest.main()
