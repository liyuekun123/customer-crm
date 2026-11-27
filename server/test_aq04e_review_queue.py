"""AQ-04E agent-prepared, still-human-approved drafts on fixed QA DB only."""
from __future__ import annotations
import json
import sqlite3
import unittest
from pathlib import Path

from scripts.aq04e_prepare_review_drafts import prepare,QA

SOURCE=Path(__file__).resolve().parents[1]/"backups/aq04e_before_review_queue_20261023_095134/lanjing_verified_before_outbox.db"


class AQ04EApprovalQueueTests(unittest.TestCase):
    def setUp(self):
        src=sqlite3.connect("file:"+str(SOURCE)+"?mode=ro",uri=True)
        dst=sqlite3.connect(str(QA))
        src.backup(dst)
        dst.close();src.close()
        self.assertTrue(QA.exists())

    def _db(self):
        conn=sqlite3.connect("file:"+str(QA)+"?mode=ro",uri=True)
        conn.row_factory=sqlite3.Row
        return conn

    def test_dryrun_never_adds_outbox(self):
        before=self._db()
        count=before.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0]
        before.close()
        result=prepare(QA,apply=False)
        self.assertEqual(set(result["created"]),{"PRO-0008","PRO-0020","PRO-0026"})
        self.assertFalse(result["sent"])
        self.assertEqual(result["before_counts"],result["after_counts"])
        after=self._db()
        self.assertEqual(after.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],count)
        after.close()

    def test_apply_three_distinct_approval_only_messages(self):
        before=prepare(QA,apply=False)["before_counts"]
        out=prepare(QA,apply=True)
        self.assertEqual(set(out["created"]),{"PRO-0008","PRO-0020","PRO-0026"})
        db=self._db()
        for cid,item in out["created"].items():
            msg=dict(db.execute("SELECT * FROM email_outbox WHERE id=?",(item["outbox_id"],)).fetchone())
            meta=json.loads(msg["ai_metadata_json"])
            self.assertEqual(meta["aq04d_candidate_id"],cid)
            self.assertEqual(meta["preparation_origin"],"assistant_on_user_request")
            self.assertFalse(meta["operator_confirmation"])
            self.assertFalse(meta["dispatch_authorized"])
            self.assertEqual(msg["status"],"awaiting_approval")
            self.assertEqual(msg["approval_status"],"awaiting_approval")
            for name in ("sent_at","approved_at","scheduled_at","send_at_utc"):
                self.assertIsNone(msg[name])
            self.assertTrue(msg["send_at_beijing"])
            self.assertEqual(msg["cc"],None)
            self.assertIn("Qingdao Lanjing Chemical",msg["body_text"])
            self.assertNotIn("Luoke",msg["body_text"])
        db.close()
        self.assertEqual(out["after_counts"]["email_outbox"],before["email_outbox"]+3)
        self.assertEqual(out["after_counts"]["customers"],before["customers"])
        self.assertEqual(out["after_counts"]["tasks"],before["tasks"])

    def test_idempotency_does_not_duplicate(self):
        first=prepare(QA,apply=True)
        repeat=prepare(QA,apply=True)
        self.assertEqual(repeat["created"],{})
        self.assertEqual(len(repeat["already_prepared"]),3)
        self.assertEqual(repeat["before_counts"],repeat["after_counts"])
        self.assertEqual(repeat["after_counts"]["email_outbox"],first["after_counts"]["email_outbox"])

    def test_invalid_or_unverified_contact_blocks_whole_batch(self):
        c=sqlite3.connect(str(QA))
        c.execute("UPDATE contacts SET email_mx=NULL,verify_result=NULL,verified_at=NULL WHERE id='CON-0083'")
        c.commit();c.close()
        with self.assertRaises(ValueError):
            prepare(QA,apply=True)
        db=self._db()
        self.assertEqual(db.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],26)
        db.close()

    def test_other_database_rejected(self):
        with self.assertRaises(ValueError):
            prepare("/tmp/unrelated_lanjing.db",apply=True)


if __name__=="__main__":
    unittest.main()
