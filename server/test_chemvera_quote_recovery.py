"""Chemvera exact sent-mail provenance backfill on an isolated Lanjing snapshot."""
from __future__ import annotations
import sqlite3
import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from scripts.chemvera_quote_recovery import QA, replay, ROOT

BACKUP = ROOT / "backups/chemvera_quote_recovery_20261023_213421/lanjing_before.db"


@unittest.skipUnless(BACKUP.is_file(),
    'Original 2026-10-23 Chemvera provenance snapshot is absent; no replay without its real source')
class ChemveraQuoteRecoveryTests(unittest.TestCase):
    def setUp(self):
        from_db=sqlite3.connect("file:"+str(BACKUP)+"?mode=ro",uri=True)
        to_db=sqlite3.connect(str(QA))
        from_db.backup(to_db)
        from_db.close()
        to_db.close()

    def count(self, name):
        db=sqlite3.connect("file:"+str(QA)+"?mode=ro",uri=True)
        n=db.execute("SELECT COUNT(*) FROM "+name).fetchone()[0]
        db.close()
        return n

    def test_dry_run_does_not_change_database(self):
        before={name:self.count(name) for name in ("quotes","email_outbox","events","customers")}
        r=replay(QA,apply=False)
        self.assertEqual(r["projection"]["would_create"],4)
        self.assertTrue(r["protected_record_counts_unchanged"])
        self.assertEqual(before,{name:self.count(name) for name in before})

    def test_four_actual_quotes_are_added_and_idempotent(self):
        first=replay(QA,apply=True)
        self.assertEqual(first["projection"]["quotes_created"],4)
        self.assertEqual(self.count("quotes"),6)
        self.assertEqual({r["product_code"] for r in first["quotes"]},
                         {"UV-234","UV-P","HALS-944","HALS-770"})
        for quote in first["quotes"]:
            self.assertEqual(quote["incoterm"],"FOB")
            self.assertEqual(quote["destination"],"Qingdao")
            self.assertEqual(quote["event_id"],"EVT-0024")
        second=replay(QA,apply=True)
        self.assertEqual(second["projection"]["quotes_created"],0)
        self.assertEqual(second["projection"]["quotes_reused"],4)
        self.assertEqual(self.count("quotes"),6)
        self.assertFalse(second["sent_any_email"])

    def test_refuses_unsent_draft_and_never_adds_quotes(self):
        db=sqlite3.connect(str(QA))
        db.execute("UPDATE email_outbox SET status='awaiting_approval',sent_at=NULL WHERE id='EML-0026'")
        db.commit();db.close()
        with self.assertRaises(ValueError):replay(QA,apply=True)
        self.assertEqual(self.count("quotes"),2)

    def test_refuses_mismatched_or_tampered_event(self):
        db=sqlite3.connect(str(QA))
        db.execute("UPDATE events SET body=body||' extra' WHERE id='EVT-0024'")
        db.commit();db.close()
        with self.assertRaises(ValueError):replay(QA,apply=True)
        self.assertEqual(self.count("quotes"),2)

    def test_other_db_and_legacy_db_rejected(self):
        for path in (ROOT/"server/data/luoke_crm.db",Path("/tmp/quote_recovery_other.db")):
            with self.subTest(path=str(path)):
                with self.assertRaises(ValueError):replay(path,apply=True)


if __name__ == "__main__":
    unittest.main()
