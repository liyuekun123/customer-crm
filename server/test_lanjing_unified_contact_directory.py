"""Cross-company contact directory (synthetic, no production business writes)."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import db
import lanjing_unified_contact_directory as D
import lanjing_historical_referral_intelligence as R
import lanjing_development_activation_service as A


class UnifiedContactDirectoryTests(unittest.TestCase):
    def setUp(self):
        f,self.path=tempfile.mkstemp(prefix="unified-contacts-",suffix=".db")
        os.close(f)
        self.addCleanup(lambda: os.path.exists(self.path) and os.unlink(self.path))
        self.conn=db.get_conn(self.path)
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.conn.execute("""CREATE TABLE IF NOT EXISTS lanjing_history_links(
            lanjing_customer_id TEXT UNIQUE,legacy_customer_id TEXT UNIQUE,
            shared_identity_id TEXT)""")
        self.conn.execute("""INSERT INTO customers(
            id,name,domain,status,created_at,updated_at)
            VALUES('CUS-SYN','Synthetic Polymer','synthetic.test',
                   '待开发','2026-10-27','2026-10-27')""")
        self.conn.execute("""INSERT INTO lanjing_history_links(
            lanjing_customer_id,legacy_customer_id,shared_identity_id)
            VALUES('CUS-SYN','CUS-9999','KID:CUS-9999')""")
        self.conn.execute("""INSERT INTO contacts(
            id,customer_id,email,role,role_class,source,name,
            verify_result,email_mx,verified_at,is_do_not_send,is_primary)
            VALUES('CON-PUBLIC','CUS-SYN','info@synthetic.test',
                 'Office','其他','Agent官网研究:synthetic.test',NULL,
                 '通过',1,'2026-10-26',0,1)""")
        self.conn.commit()
        self.customer=dict(self.conn.execute(
            "SELECT * FROM customers WHERE id='CUS-SYN'").fetchone())

    def history(self,blocked=False):
        return {
            "identity_id":"KID:CUS-9999",
            "company":{"legacy_customer_id":"CUS-9999"},
            "historical_only":{"status":"已回复",
                 "last_contact_at":"2026-09-11 16:43"},
            "contacts":[{"legacy_contact_id":"CON-OLD",
                "name":"Theo Buyer","role":"Purchasing",
                "email_addresses":["theo@synthetic.test"],
                "legacy_is_do_not_send":False}],
            "evidence":[{"evidence_id":"EVT-SYN",
                "direction":"inbound","evidence_kind":"customer_reply",
                "observed_at":"2026-09-11 16:34",
                "summary":"Please send an email to these addresses: "
                          "theo@synthetic.test"}],
            "restrictions":([{"severity":"hard_block","channel":"email",
                              "address":"theo@synthetic.test"}]
                             if blocked else []),
        }

    def test_merges_identity_once_and_keeps_legal_entity_stages_distinct(self):
        self.conn.execute("""INSERT INTO contacts(
            id,customer_id,email,name,role,role_class,source,verify_result,
            email_mx,verified_at,is_do_not_send)
            VALUES('CON-THEO','CUS-SYN','theo@synthetic.test',
            'Theo Buyer','Purchasing','采购','historical_review','通过',1,
            '2026-10-27',0)""")
        self.conn.commit()
        h=self.history()
        first=D.reconcile_customer(self.conn,self.customer,h)
        again=D.reconcile_customer(self.conn,self.customer,h)
        self.assertEqual(first["distinct_contacts"],2)
        self.assertEqual(again["distinct_contacts"],2)
        snapshot=D.load(self.conn,"CUS-SYN")
        self.assertEqual(len(snapshot["contacts"]),2)
        self.assertEqual(snapshot["relation"]["luoke_status"],"已回复")
        self.assertEqual(snapshot["relation"]["lanjing_status"],"待开发")
        buyer=snapshot["contacts"][0]
        self.assertEqual(buyer["email"],"theo@synthetic.test")
        self.assertEqual(buyer["current_contact_id"],"CON-THEO")
        self.assertEqual(json.loads(buyer["luoke_contact_ids_json"]),["CON-OLD"])
        self.assertEqual(json.loads(buyer["explicit_referral_refs_json"]),["EVT-SYN"])
        self.assertEqual(buyer["eligible_for_lanjing"],1)
        chosen=A.contact_choice(h,self.customer,conn=self.conn)
        self.assertEqual(chosen[2],"theo@synthetic.test")
        self.assertEqual(chosen[4],"CON-THEO")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_old_hard_stop_beats_current_verified_and_never_falls_back_to_info(self):
        self.conn.execute("""INSERT INTO contacts(
            id,customer_id,email,name,role,role_class,source,verify_result,
            email_mx,verified_at,is_do_not_send)
            VALUES('CON-THEO','CUS-SYN','theo@synthetic.test',
             'Theo Buyer','Purchasing','采购','manual','通过',1,'2026-10-27',0)""")
        self.conn.commit()
        h=self.history(blocked=True)
        D.reconcile_customer(self.conn,self.customer,h)
        snapshot=D.load(self.conn,"CUS-SYN")
        buyer=next(x for x in snapshot["contacts"]
                   if x["email"]=="theo@synthetic.test")
        self.assertEqual(buyer["historical_blocked"],1)
        self.assertEqual(buyer["eligible_for_lanjing"],0)
        self.assertIsNone(A.contact_choice(h,self.customer,conn=self.conn))
        self.assertIsNotNone(R.relationship_first_touch_block(
            self.conn,self.customer,h,"info@synthetic.test"))

    def test_stale_local_suppression_invalidates_cache_until_sync(self):
        D.reconcile_customer(self.conn,self.customer,self.history())
        self.assertIsNotNone(D.load(self.conn,"CUS-SYN"))
        self.conn.execute("""UPDATE contacts SET is_do_not_send=1
            WHERE id='CON-PUBLIC'""")
        self.conn.commit()
        self.assertIsNone(D.load(self.conn,"CUS-SYN"))
        D.reconcile_customer(self.conn,self.customer,self.history())
        rec=next(x for x in D.load(self.conn,"CUS-SYN")["contacts"]
                 if x["email"]=="info@synthetic.test")
        self.assertEqual(rec["effective_do_not_send"],1)

    def test_two_legacy_emails_one_person_separate_address_permissions(self):
        h=self.history()
        h["contacts"][0]["email_addresses"].append("theo.alt@synthetic.test")
        self.conn.execute("""INSERT INTO contacts(
            id,customer_id,email,name,role,role_class,source,verify_result,
            email_mx,verified_at,is_do_not_send)
            VALUES('CON-SECOND','CUS-SYN','theo.alt@synthetic.test',
                   'Theo Buyer','Purchasing','采购','official',
                   '通过',1,'2026-10-27',0)""")
        self.conn.commit()
        D.reconcile_customer(self.conn,self.customer,h)
        snapshot=D.load(self.conn,"CUS-SYN")
        first=next(x for x in snapshot["contacts"]
                   if x["email"]=="theo@synthetic.test")
        second=next(x for x in snapshot["contacts"]
                    if x["email"]=="theo.alt@synthetic.test")
        self.assertEqual(first["person_identity_id"],
                         second["person_identity_id"])
        self.assertEqual(len(json.loads(second["email_aliases_json"])),2)
        self.assertEqual(first["eligible_for_lanjing"],0)
        self.assertEqual(second["eligible_for_lanjing"],1)

    def test_worker_batch_includes_customers_without_luoke_history(self):
        self.conn.execute("""INSERT INTO customers(
            id,name,status,created_at,updated_at)
            VALUES('CUS-FRESH','Synthetic B','待开发',
                   '2026-10-27','2026-10-27')""")
        self.conn.commit()
        with patch.object(D.KNOWLEDGE,"status",return_value={
                     "source_sha256":"fixture-rev"}):
            results=D.sync_batch(self.conn,limit=10,
                history_lookup=lambda legacy:self.history(),revision="fixture-rev")
        self.assertEqual(results["synced"],2)
        self.assertEqual(D.load(self.conn,"CUS-FRESH")["relation"]
                         ["lanjing_status"],"待开发")
        self.assertEqual(D.load(self.conn,"CUS-FRESH")["relation"]
                         ["luoke_status"],None)
        again=D.sync_batch(self.conn,limit=10,
            history_lookup=lambda legacy:self.history(),revision="fixture-rev")
        self.assertEqual(again["synced"],0)


if __name__=="__main__":
    unittest.main()
