"""AQ-02D development evidence insertions, safety and idempotence on a private copy."""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT/"scripts"))
import aq02d_devprep_enrichment as AQ

BASE=ROOT/"backups/aq02d_devprep_20261023_072235/lanjing_before.db"


class AQ02DDevelopmentPreparationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="aq02d_devprep_test_",dir=str(ROOT/"backups"))
        self.path=Path(self.temp.name)/"lanjing_qa.db"
        src=sqlite3.connect("file:"+str(BASE)+"?mode=ro",uri=True)
        dst=sqlite3.connect(str(self.path))
        src.backup(dst)
        src.close();dst.close()

    def tearDown(self):
        self.temp.cleanup()

    def snapshot(self):
        c=sqlite3.connect(str(self.path))
        counts={t:c.execute("select count(*) from "+t).fetchone()[0] for t in
                ("customers","contacts","tasks","email_outbox","whatsapp_outbox",
                 "prospect_candidates","prospect_product_matches","prospect_contacts","prospect_evidence")}
        c.close()
        return counts

    def test_default_dry_run_no_effect(self):
        before=self.snapshot()
        x=AQ.run(self.path)
        self.assertEqual(x["inserted_contacts"],2)
        self.assertEqual(x["inserted_evidence"],7)
        self.assertEqual(self.snapshot(),before)

    def test_apply_is_idempotent_and_channels_are_only_likely(self):
        before=self.snapshot()
        first=AQ.run(self.path,apply=True)
        self.assertEqual((first["inserted_contacts"],first["inserted_evidence"]),(2,7))
        after=self.snapshot()
        for t in ("customers","contacts","tasks","email_outbox","whatsapp_outbox",
                  "prospect_candidates","prospect_product_matches"):
            self.assertEqual(before[t],after[t])
        self.assertEqual(after["prospect_contacts"]-before["prospect_contacts"],2)
        self.assertEqual(after["prospect_evidence"]-before["prospect_evidence"],7)
        c=sqlite3.connect(str(self.path))
        self.assertEqual(c.execute("select count(*) from prospect_contacts where id like 'PCO-AQ02D-DUROMER-%' and verification_status='likely'").fetchone()[0],2)
        self.assertEqual(c.execute("select count(*) from prospect_contacts where id like 'PCO-AQ02D-DUROMER-%' and verification_status='accepted'").fetchone()[0],0)
        self.assertEqual(c.execute("select count(*) from prospect_evidence where provenance='aq02d:official_public_profile_nonpurchase' and product_code is null").fetchone()[0],7)
        c.close()
        second=AQ.run(self.path,apply=True)
        self.assertEqual((second["inserted_contacts"],second["inserted_evidence"]),(0,0))
        self.assertEqual(self.snapshot(),after)

    def test_reject_unexpected_company_state_before_mutation(self):
        c=sqlite3.connect(str(self.path))
        c.execute("update prospect_candidates set domain='unrelated.example' where id='PRO-0011'")
        c.commit();c.close()
        before=self.snapshot()
        with self.assertRaises(ValueError):
            AQ.run(self.path,apply=True)
        self.assertEqual(self.snapshot(),before)

    def test_reject_conflicting_existing_record(self):
        c=sqlite3.connect(str(self.path))
        c.execute("""INSERT INTO prospect_contacts
             (id,candidate_id,email,verification_status,source_type,confidence,created_at,updated_at)
             VALUES('PCO-AQ02D-DUROMER-LUCY','PRO-0011','wrong@example.com','accepted','manual',0,'2026-10-23','2026-10-23')""")
        c.commit();c.close()
        before=self.snapshot()
        with self.assertRaises(ValueError):
            AQ.run(self.path,apply=True)
        self.assertEqual(self.snapshot(),before)

    def test_blocks_legacy_and_random_db_paths(self):
        for path in (AQ.LUOKE,ROOT/"random_fake_copy.db"):
            with self.subTest(path=str(path)):
                with self.assertRaises(ValueError):
                    AQ.run(path,apply=True)


if __name__=="__main__":
    unittest.main()
