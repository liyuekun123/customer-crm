"""AQ-02D evidence repair regression: only independent clone is modified."""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0,str(PROJECT/"scripts"))
import aq02d_evidence_repair as R

BASE = PROJECT/"backups/aq02d_20261023_065443/lanjing_before.db"
BACKUPS = PROJECT/"backups"


class AQ02DEvidenceRepairTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=BACKUPS,prefix="aq02d_test_")
        self.path=Path(self.tmp.name)/"lanjing_test.db"
        a=sqlite3.connect("file:"+str(BASE)+"?mode=ro",uri=True)
        b=sqlite3.connect(str(self.path))
        a.backup(b)
        a.close()
        b.close()

    def tearDown(self):
        self.tmp.cleanup()

    def conn(self):
        c=sqlite3.connect(str(self.path))
        c.row_factory=sqlite3.Row
        return c

    def counts(self):
        c=self.conn()
        result={t:c.execute("SELECT COUNT(*) FROM "+t).fetchone()[0]
                for t in ("customers","contacts","tasks","email_outbox","whatsapp_outbox",
                          "prospect_candidates","prospect_contacts","prospect_product_matches",
                          "prospect_category_fit_shadow")}
        c.close()
        return result

    def test_dry_run_leaves_data_unchanged(self):
        before=self.counts()
        c=self.conn()
        before_name=c.execute("SELECT company_name FROM prospect_candidates WHERE id='PRO-0011'").fetchone()[0]
        c.close()
        result=R.run(self.path,apply=False)
        self.assertEqual(result["mode"],"dry_run")
        self.assertEqual(result["appended_audits"],6)
        self.assertEqual(self.counts(),before)
        c=self.conn()
        self.assertEqual(c.execute("SELECT company_name FROM prospect_candidates WHERE id='PRO-0011'").fetchone()[0],before_name)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM prospect_evidence WHERE provenance='aq02d:official_fact_with_limits'").fetchone()[0],0)
        c.close()

    def test_apply_is_bounded_preserves_commercial_and_pilot(self):
        before=self.counts()
        outcome=R.run(self.path,apply=True)
        self.assertTrue(outcome["commercial_and_pilot_unchanged"])
        self.assertEqual(self.counts(),before)
        c=self.conn()
        self.assertEqual(c.execute("PRAGMA integrity_check").fetchone()[0],"ok")
        self.assertEqual(c.execute("SELECT COUNT(*) FROM prospect_evidence WHERE provenance='aq02d:official_fact_with_limits'").fetchone()[0],6)
        self.assertEqual(c.execute("SELECT company_name FROM prospect_candidates WHERE id='PRO-0011'").fetchone()[0],"Duromer Products Vietnam Limited")
        self.assertEqual(c.execute("SELECT country_validation_status FROM prospect_candidates WHERE id='PRO-0011'").fetchone()[0],"likely")
        self.assertEqual(c.execute("SELECT verification_status FROM prospect_contacts WHERE id='PCO-7f3343513eb3'").fetchone()[0],"likely")
        self.assertEqual(c.execute("SELECT verification_status FROM prospect_contacts WHERE id='PCO-15a6e8529805'").fetchone()[0],"rejected")
        self.assertEqual(c.execute("SELECT verification_status FROM prospect_contacts WHERE id='PCO-27681d93399a'").fetchone()[0],"likely")
        self.assertEqual(c.execute("SELECT buyer_fit FROM prospect_candidates WHERE id='PRO-0034'").fetchone()[0],"mixed_peer_buyer")
        self.assertEqual(c.execute("SELECT country_validation_status FROM prospect_candidates WHERE id='PRO-0017'").fetchone()[0],"likely")
        self.assertEqual(c.execute("SELECT discovery_status FROM prospect_candidates WHERE id='PRO-0036'").fetchone()[0],"rejected")
        for pid in ("PRO-0008","PRO-0020","PRO-0026"):
            self.assertEqual(c.execute("SELECT discovery_status FROM prospect_candidates WHERE id=?",(pid,)).fetchone()[0],"on_hold")
            self.assertIsNone(c.execute("SELECT crm_customer_id FROM prospect_candidates WHERE id=?",(pid,)).fetchone()[0])
        for row in c.execute("SELECT product_code,metadata_json FROM prospect_evidence WHERE provenance='aq02d:official_fact_with_limits'"):
            self.assertIsNone(row["product_code"])
            self.assertIn('"no_outbound_authorization": true',row["metadata_json"])
        c.close()

    def test_second_attempt_fails_closed_without_duplicates(self):
        R.run(self.path,apply=True)
        before=self.counts()
        with self.assertRaises(ValueError):
            R.run(self.path,apply=True)
        self.assertEqual(self.counts(),before)
        c=self.conn()
        self.assertEqual(c.execute("SELECT COUNT(*) FROM prospect_evidence WHERE provenance='aq02d:official_fact_with_limits'").fetchone()[0],6)
        c.close()

    def test_drift_before_apply_fails_without_any_write(self):
        c=self.conn()
        c.execute("UPDATE prospect_candidates SET company_name='Other Company' WHERE id='PRO-0011'")
        c.commit()
        c.close()
        with self.assertRaises(ValueError):
            R.run(self.path,apply=True)
        c=self.conn()
        self.assertEqual(c.execute("SELECT verification_status FROM prospect_contacts WHERE id='PCO-15a6e8529805'").fetchone()[0],"accepted")
        self.assertEqual(c.execute("SELECT COUNT(*) FROM prospect_evidence WHERE provenance='aq02d:official_fact_with_limits'").fetchone()[0],0)
        c.close()

    def test_archive_and_untrusted_paths_rejected(self):
        for path in (R.ARCHIVE, PROJECT/"random_copy.db"):
            with self.subTest(path=str(path)):
                with self.assertRaises(ValueError):
                    R.run(path,apply=True)


if __name__=="__main__":
    unittest.main()
