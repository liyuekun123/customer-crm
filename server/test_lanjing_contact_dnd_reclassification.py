"""Synthetic-only audit for owner-approved repair of historical machine holds."""
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest

import db
import services as SV
import lanjing_contact_dnd_reclassification as M


class ReclassificationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/"lanjing_crm.db"
        self.backup=Path(self.temp.name)/"fixture_backup.sqlite3"
        self.c=db.get_conn(str(self.path))
        self.addCleanup(self.c.close)
        db.init_db(self.c)
        self.c.execute("""CREATE TABLE IF NOT EXISTS lanjing_history_links(
            lanjing_customer_id TEXT,legacy_customer_id TEXT,
            shared_identity_id TEXT,verified_at TEXT,verified_by TEXT,linked_at TEXT)""")
        for customer,domain,excluded,reason,status in (
            ("CUS-A","synthetic.example",0,None,"待开发"),
            ("CUS-B","external.example",1,M.INTAKE_PENDING_HOLD,"待背调")):
            self.c.execute("""INSERT INTO customers
                (id,name,domain,status,excluded,exclude_reason,created_at,updated_at)
                VALUES(?,?,?,?,?,?,'2026-11-09','2026-11-09')""",
                (customer,customer,domain,status,excluded,reason))
        self.c.execute("""INSERT INTO lanjing_history_links
          (lanjing_customer_id,legacy_customer_id) VALUES('CUS-A','OLD-A')""")
        self.contacts=[
            ("CON-L","CUS-A","buyer@synthetic.example",
             "LUOKE_SAVED_CONTACT:LC-A",M.SOURCE_NOTES["legacy"][1],"待核验"),
            ("CON-O","CUS-A","procurement@synthetic.example",
             "Agent官网研究:https://synthetic.example/contact",M.SOURCE_NOTES["official"][1],"待核验"),
            ("CON-E","CUS-B","info@external.example",
             "External Agent API:third_party",M.SOURCE_NOTES["external"][1],"待核验"),
            ("CON-EMPTY","CUS-A",None,
             "Agent官网研究:https://synthetic.example/contact",M.SOURCE_NOTES["official"][1],"待核验"),
            ("CON-MANUAL","CUS-A","humanhold@synthetic.example",
             "Agent官网研究:https://synthetic.example/contact",M.SOURCE_NOTES["official"][1],"待核验"),
            ("CON-HARD","CUS-A","blocked@synthetic.example",
             "LUOKE_SAVED_CONTACT:LC-B",M.SOURCE_NOTES["legacy"][1],"待核验"),
            ("CON-OLD-STOP","CUS-A","historicstop@synthetic.example",
             "Agent官网研究:https://synthetic.example/contact",M.SOURCE_NOTES["official"][1],"待核验"),
            ("CON-BOUNCE","CUS-A","bounce@synthetic.example",
             "Agent官网研究:https://synthetic.example/contact",M.SOURCE_NOTES["official"][1],"退信"),
        ]
        for cid,cust,email,source,note,status in self.contacts:
            self.c.execute("""INSERT INTO contacts
               (id,customer_id,email,source,verify_result,verify_note,is_do_not_send)
               VALUES(?,?,?,?,?,?,1)""",(cid,cust,email,source,status,note))
        SV.log_change(self.c,"contacts","CON-MANUAL","is_do_not_send",0,1,
            actor="usr_alex",reason="Customer explicitly requested no contact")
        self.c.execute("""INSERT INTO email_outbox
            (id,customer_id,to_addr,status,approval_status,created_at,updated_at)
            VALUES('EML-SYNTH','CUS-A','outside@synthetic.example','scheduled',
                'approved','2026-11-09','2026-11-09')""")
        self.c.commit()
        with sqlite3.connect(self.backup) as dest:
            self.c.backup(dest)
        self.sha=hashlib.sha256(self.backup.read_bytes()).hexdigest()

    def _knowledge(self):
        k=sqlite3.connect(":memory:")
        k.row_factory=sqlite3.Row
        k.executescript("""CREATE TABLE customer_identity(
            identity_id TEXT,legacy_customer_id TEXT,legacy_excluded INTEGER);
            CREATE TABLE contact_identity(
            legacy_contact_id TEXT,customer_identity_id TEXT,
            business_email TEXT,legacy_is_do_not_send INTEGER,
            legacy_verify_result TEXT,legacy_email_status TEXT);
            CREATE TABLE contact_restrictions(
            customer_identity_id TEXT,severity TEXT,category TEXT,
            channel TEXT,address TEXT);
            INSERT INTO customer_identity VALUES('ID-A','OLD-A',0);
            INSERT INTO contact_identity VALUES('LC-A','ID-A',
              'buyer@synthetic.example',0,NULL,NULL);
            INSERT INTO contact_identity VALUES('LC-B','ID-A',
              'blocked@synthetic.example',0,NULL,NULL);
            INSERT INTO contact_identity VALUES('LC-C','ID-A',
              'historicstop@synthetic.example',1,NULL,NULL);
            INSERT INTO contact_restrictions VALUES(
              'ID-A','hard_block','legacy_do_not_send',
              'email','blocked@synthetic.example');""")
        return k

    def _run(self, apply=False, sha=None):
        return M.run(str(self.path),knowledge=self._knowledge(),
            backup_path=str(self.backup),backup_sha256=sha or self.sha,
            expect_pending=7,apply=apply)

    def test_preview_exact_facts_no_mutation(self):
        report=self._run()
        self.assertEqual(report['mode'],'preview')
        self.assertEqual(report['in_scope'],7)
        self.assertEqual(report['eligible'],3)
        self.assertEqual(report['retained'],4)
        self.assertEqual(report['changed'],0)
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM contacts WHERE is_do_not_send=0").fetchone()[0],0)

    def test_apply_only_false_dnd_keep_mx_approval_and_sending_unchanged(self):
        report=self._run(apply=True)
        self.assertEqual((report['changed'],report['eligible']), (3,3))
        for cid in ("CON-L","CON-O","CON-E"):
            record=self.c.execute("""SELECT is_do_not_send,verify_result,verified_at,email_mx
                 FROM contacts WHERE id=?""",(cid,)).fetchone()
            self.assertEqual(tuple(record),(0,"待核验",None,None))
        for cid in ("CON-EMPTY","CON-MANUAL","CON-HARD","CON-OLD-STOP","CON-BOUNCE"):
            self.assertEqual(self.c.execute(
               "SELECT is_do_not_send FROM contacts WHERE id=?",(cid,)).fetchone()[0],1)
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM email_outbox WHERE status='scheduled'").fetchone()[0],1)
        changes=list(self.c.execute("""SELECT actor,reason,evidence_json
             FROM change_log WHERE actor=?""",(M.ACTOR,)))
        self.assertEqual(len(changes),3)
        self.assertTrue(all('verification' in x[2] for x in changes))
        # The verified backup remains a complete PRE-MIGRATION restore point.
        with sqlite3.connect(self.backup) as restored:
            self.assertEqual(restored.execute(
                "SELECT COUNT(*) FROM contacts WHERE is_do_not_send=1").fetchone()[0],8)

    def test_stale_snapshot_cannot_release_newly_modified_contact(self):
        self.c.execute("UPDATE contacts SET email='replaced@synthetic.example' WHERE id='CON-L'")
        self.c.commit()
        report=self._run(apply=True)
        self.assertEqual(report['changed'],2)
        self.assertEqual(self.c.execute("SELECT is_do_not_send FROM contacts WHERE id='CON-L'").fetchone()[0],1)
        self.assertEqual(report['retained_reasons']['legacy:changed_since_verified_backup'],1)

    def test_invalid_backup_hash_aborts_before_business_changes(self):
        with self.assertRaises(RuntimeError):
            self._run(apply=True,sha='0'*64)
        self.assertEqual(self.c.execute(
            "SELECT count(*) FROM contacts WHERE is_do_not_send=0").fetchone()[0],0)


if __name__=='__main__':
    unittest.main()
