"""Replay protections for WPS purchasing-department CC restoration."""
from __future__ import annotations
import sqlite3
import unittest
from pathlib import Path

from scripts.wps_reply_all_cc_repair import QA, ROOT, repair
import email_outbox_service as EOS

BASE=ROOT/"backups/wps_reply_all_20261023_214442/lanjing_before.db"


class WpsReplyAllRepairTests(unittest.TestCase):
    def setUp(self):
        source=sqlite3.connect("file:"+str(BASE)+"?mode=ro",uri=True)
        target=sqlite3.connect(str(QA))
        source.backup(target)
        source.close();target.close()

    def read(self):
        c=sqlite3.connect("file:"+str(QA)+"?mode=ro",uri=True)
        c.row_factory=sqlite3.Row
        return c

    def test_dry_run_does_not_create_approval_or_send(self):
        before=self.read()
        first=dict(before.execute("SELECT * FROM email_outbox WHERE id='EML-0095'").fetchone())
        before.close()
        outcome=repair(QA,apply=False)
        self.assertEqual(outcome["cc"],"acquisti@wps-italy.com")
        self.assertFalse(outcome["changed"])
        after=self.read()
        self.assertEqual(dict(after.execute("SELECT * FROM email_outbox WHERE id='EML-0095'").fetchone()),first)
        after.close()

    def test_apply_preserves_original_body_and_thread_and_recomputes_hash(self):
        before=self.read()
        old=dict(before.execute("SELECT * FROM email_outbox WHERE id='EML-0095'").fetchone())
        count=before.execute("SELECT count(*) FROM email_outbox").fetchone()[0]
        before.close()
        result=repair(QA,apply=True)
        self.assertTrue(result["changed"])
        after=self.read()
        msg=dict(after.execute("SELECT * FROM email_outbox WHERE id='EML-0095'").fetchone())
        self.assertEqual(msg["cc"],"acquisti@wps-italy.com")
        for field in ("to_addr","subject","body_text","body_html","send_at_beijing","references_json","in_reply_to"):
            self.assertEqual(msg[field],old[field])
        self.assertEqual(msg["status"],"awaiting_approval")
        self.assertIsNone(msg["approved_at"])
        self.assertIsNone(msg["sent_at"])
        self.assertIsNone(msg["scheduled_at"])
        self.assertEqual(msg["content_hash"],EOS.compute_content_hash(msg))
        self.assertEqual(after.execute("SELECT count(*) FROM email_outbox").fetchone()[0],count)
        self.assertTrue(after.execute(
            "SELECT 1 FROM change_log WHERE entity='email_outbox' AND entity_id='EML-0095' AND field='cc'"
        ).fetchone())
        after.close()

    def test_repeat_apply_is_idempotent(self):
        repair(QA,apply=True)
        again=repair(QA,apply=True)
        self.assertFalse(again["changed"])
        self.assertTrue(again["already_correct"])

    def test_scheduled_message_never_mutated(self):
        c=sqlite3.connect(str(QA))
        c.execute("UPDATE email_outbox SET status='scheduled',scheduled_at='2026-10-23 21:30:00' WHERE id='EML-0095'")
        c.commit();c.close()
        with self.assertRaises(ValueError):repair(QA,apply=True)

    def test_spoofed_header_or_dnd_cc_never_applied(self):
        c=sqlite3.connect(str(QA))
        c.execute("UPDATE email_inbound SET cc_json='[]' WHERE id='INB-1d92b6a99c9a679ab332'")
        c.commit();c.close()
        with self.assertRaises(ValueError):repair(QA,apply=True)
        self.assertEqual(self.read().execute("SELECT cc FROM email_outbox WHERE id='EML-0095'").fetchone()[0],"")

    def test_unapproved_original_cannot_be_replayed_on_other_database(self):
        with self.assertRaises(ValueError):
            repair(ROOT/"server/data/luoke_crm.db",apply=True)


if __name__=="__main__":unittest.main()
