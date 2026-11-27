"""Internal-only retained-contact recovery tests. Synthetic firms and mock DNS."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import crm_contact_research_service as RESEARCH
import lanjing_legacy_card_contact_sync as CARDS
import lanjing_development_activation_service as ACT

class ArchivedContactVerificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn=db.get_conn(str(Path(self.tmp.name)/"sandbox.db"))
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.conn.execute("""CREATE TABLE IF NOT EXISTS lanjing_history_links(
           lanjing_customer_id TEXT PRIMARY KEY,legacy_customer_id TEXT NOT NULL)""")
        self.conn.execute(
            """INSERT INTO customers(id,name,domain,country,status,excluded,created_at,updated_at)
               VALUES('CUS-FAKE','Example Polymers','example-polymers.test',
                      '德国','待开发',0,'now','now')""")
        self.conn.execute(
            "INSERT INTO lanjing_history_links(lanjing_customer_id,legacy_customer_id)"
            " VALUES('CUS-FAKE','CUS-9999')")
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,email,source,
                     verify_result,verify_note,is_do_not_send,is_primary)
               VALUES('CON-FAKE','CUS-FAKE','E. Buyer','Procurement',
                   'buyer@example-polymers.test',?,'待核验',?,1,0)""",
            (CARDS.PREFIX+"CON-001",CARDS.HOLD))
        self.conn.commit()
        self.company=dict(self.conn.execute(
            "SELECT * FROM customers WHERE id='CUS-FAKE'").fetchone())
        self.good={"result":"通过","mx_status":"ok"}
        self.history={"contact_eligibility":"verify_new_company_contact_rights",
                      "historical_only":{"excluded":False},"restrictions":[]}

    def verify(self,*,url="https://example-polymers.test/contact",records=None):
        contact=dict(self.conn.execute(
            "SELECT * FROM contacts WHERE id='CON-FAKE'").fetchone())
        with patch("customer_knowledge_service.history",return_value=(records or self.history)),\
             patch("lanjing_country_release_service.has_owner_release",return_value=False):
            return RESEARCH._refresh_archived_contact_from_official_evidence(
                self.conn,self.company,contact,
                email="buyer@example-polymers.test",source_url=url,
                candidate={"role_type":"procurement"},
                verifier=lambda *_args,**_kwargs:self.good)

    def test_verified_official_match_promotes_only_the_original_temporary_hold(self):
        out=self.verify()
        self.assertTrue(out["promoted"])
        c=self.conn.execute("SELECT * FROM contacts WHERE id='CON-FAKE'").fetchone()
        self.assertEqual((c["verify_result"],c["is_do_not_send"],c["email_mx"]),
                         ("通过",0,1))
        self.assertFalse(self.verify()["promoted"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_hard_email_suppression_blocks_release(self):
        records={**self.history,"contact_eligibility":"blocked",
                 "restrictions":[{"severity":"hard_block","channel":"email",
                                  "address":"buyer@example-polymers.test",
                                  "evidence_ref":"fixture:optout"}]}
        self.assertFalse(self.verify(records=records)["promoted"])
        self.assertEqual(self.conn.execute(
            "SELECT is_do_not_send FROM contacts WHERE id='CON-FAKE'").fetchone()[0],1)

    def test_non_official_domain_and_bad_mx_do_not_unlock(self):
        self.assertFalse(self.verify(url="https://directory.example.net/contact")["promoted"])
        self.good={"result":"无MX","mx_status":"missing"}
        self.assertFalse(self.verify()["promoted"])

    def test_human_contact_suppression_cannot_be_overridden(self):
        self.conn.execute(
            """INSERT INTO change_log(entity,entity_id,field,old_value,new_value,
               actor,reason,changed_at) VALUES(
               'contacts','CON-FAKE','is_do_not_send','0','1',
               'web','human opted out','now')""")
        self.conn.commit()
        self.assertFalse(self.verify()["promoted"])

    def test_official_research_reuses_old_card_instead_of_creating_duplicate(self):
        evidence={"contacts":[{
            "source_type":"company_contact_page",
            "source_url":"https://example-polymers.test/contact",
            "email":"buyer@example-polymers.test",
            "name":"E. Buyer","job_title":"Procurement Manager",
            "role_type":"procurement"}]}
        with patch("customer_knowledge_service.history",return_value=self.history),\
             patch("lanjing_country_release_service.has_owner_release",return_value=False):
            result=RESEARCH.persist_candidates(
                self.conn,self.company,evidence,
                allowed_domains={"example-polymers.test"},
                allow_official_referral=True,
                verifier=lambda *_a,**_k:self.good)
        self.assertFalse(result["created"])
        self.assertEqual(len(result["promoted"]),1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM contacts WHERE customer_id='CUS-FAKE'").fetchone()[0],1)

    def test_live_verified_reply_beats_legacy_generic(self):
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,email,name,role,source,
                verified_at,email_mx,verify_result,is_do_not_send,is_primary)
               VALUES('CON-NEW','CUS-FAKE','purchase@example-polymers.test',
                'Example Buyer','Purchasing Manager','LUOKE_REPLIED_CONTACT:fake',
                'now',1,'通过',0,1)""")
        self.conn.commit()
        with patch.object(ACT.FIRST,"_restriction_errors",return_value=[]):
            choice=ACT.contact_choice({"contacts":[{
               "legacy_contact_id":"CON-OLD","email_addresses":["sales@example-polymers.test"],
               "role":"Sales","legacy_is_do_not_send":0}]},
               self.company,conn=self.conn)
        self.assertEqual(choice[2],"purchase@example-polymers.test")
        self.assertEqual(choice[4],"CON-NEW")

if __name__=="__main__":unittest.main()
