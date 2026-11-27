"""M724 exact transport proof + safe local legacy SQLite file hardening.

Every mailbox and mail ID is fictional; all queue/content modifications
occur in temporary databases. No SMTP, IMAP, Keychain or production data.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import multi_sales_mail_hub_history_m724 as HISTORY
import multi_sales_mail_hub_permissions_m724 as PERMISSIONS

SENDER="usr_fictional_alex"
ACCOUNT="mail_fictional_alex"


def physical_row(external_id="EML-FICT-1",*,state="sent",smtp="fake-smtp-1",
                 msgid="fake-queue-1",digest="fake-hash-1",
                 to_addr="buyer@example.test",cc="",archived="archived"):
    return (external_id,state,msgid,smtp,digest,to_addr,cc,archived)


def formal_row(email_id="EML-FICT-1",*,state="sent",owner=SENDER,mailbox=None,
               smtp="fake-smtp-1",msgid="fake-queue-1",digest="fake-hash-1",
               to_addr="buyer@example.test",cc=""):
    return (email_id,state,owner,mailbox,msgid,smtp,digest,to_addr,cc)


class HistoricalProofTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(prefix="m724_mock_two_ledger_")
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.queue=self.root/"physical_legacy.db"
        self.crm=self.root/"formal_fake.db"
        self.c=sqlite3.connect(self.crm)
        self.q=sqlite3.connect(self.queue)
        self.addCleanup(self.c.close)
        self.addCleanup(self.q.close)
        self.c.execute("""CREATE TABLE email_outbox(
           id TEXT PRIMARY KEY,status TEXT,sales_owner_user_id TEXT,
           mailbox_account_id TEXT,email_mcp_msgid TEXT,smtp_message_id TEXT,
           content_hash TEXT,to_addr TEXT,cc TEXT)""")
        self.q.execute("""CREATE TABLE outbox(
           id INTEGER PRIMARY KEY,external_id TEXT,status TEXT,
           msgid TEXT,smtp_message_id TEXT,request_hash TEXT,
           to_addr TEXT,cc TEXT,archive_status TEXT)""")
        self.c.commit();self.q.commit()
        os.chmod(self.queue,0o644)

    def add(self,*,physical=None,formal=None):
        if physical is not None:
            self.q.execute("""INSERT INTO outbox(
               external_id,status,msgid,smtp_message_id,request_hash,
               to_addr,cc,archive_status) VALUES(?,?,?,?,?,?,?,?)""",
               physical)
            self.q.commit()
        if formal is not None:
            self.c.execute(
                """INSERT INTO email_outbox VALUES(?,?,?,?,?,?,?,?,?)""",
                formal)
            self.c.commit()

    def report(self):
        return HISTORY.inspect(
            self.c,self.queue,actor=SENDER,account_id=ACCOUNT)

    def test_exact_sent_proven_but_legacy_owner_unchanged_and_not_sendable(self):
        self.add(physical=physical_row(),formal=formal_row())
        evidence=self.report()
        self.assertEqual(evidence["physical_sent_count"],1)
        self.assertEqual(evidence["exact_sent_evidence_count"],1)
        self.assertEqual(evidence["classifications"],
                         {"sent_exact_physical_crm_match":1})
        self.assertEqual(evidence["strong_match_binding"],
                         {"legacy_crm_account_still_null":1})
        self.assertFalse(evidence["approved_for_migration"])
        self.assertFalse(evidence["safe_to_replay_unknown"])
        self.assertEqual(evidence["sent_or_retried"],0)
        self.assertNotIn("buyer@example.test",str(evidence))
        self.assertNotIn("EML-FICT-1",str(evidence))

    def test_exact_already_account_bound_still_no_send_authorization(self):
        self.add(physical=physical_row(),
                 formal=formal_row(mailbox=ACCOUNT))
        report=self.report()
        self.assertEqual(report["exact_sent_evidence_count"],1)
        self.assertEqual(report["strong_match_binding"],
                         {"formal_account_already_bound":1})
        self.assertFalse(report["approved_for_migration"])

    def test_hash_mismatch_is_quarantined_not_automatically_replayed(self):
        self.add(physical=physical_row(),
                 formal=formal_row(digest="different-hash"))
        report=self.report()
        self.assertEqual(report["exact_sent_evidence_count"],0)
        self.assertEqual(report["classifications"],
                         {"sent_immutable_evidence_conflict":1})
        self.assertIn("physical_sent_records_not_all_immutably_proven",
                      report["migration_blockers"])
        self.assertEqual(report["sent_or_retried"],0)

    def test_wrong_cc_recipient_or_queue_id_is_not_strong(self):
        for change in (
            {"cc":"hidden-copy@example.test"},
            {"to_addr":"other@example.test"},
            {"msgid":"wrong-queue-id"}):
            with self.subTest(change=change):
                self.q.execute("DELETE FROM outbox")
                self.c.execute("DELETE FROM email_outbox")
                self.q.commit();self.c.commit()
                self.add(physical=physical_row(),
                         formal=formal_row(**change))
                self.assertEqual(self.report()["classifications"],
                                 {"sent_immutable_evidence_conflict":1})

    def test_missing_sent_formal_job_not_assumed_a_new_customer(self):
        self.add(physical=physical_row())
        report=self.report()
        self.assertEqual(report["classifications"],
                         {"sent_no_formal_crm_job":1})
        self.assertFalse(report["customer_purchase_proven"])
        self.assertFalse(report["buyer_replied_proven"])

    def test_cross_mailbox_and_cross_owner_proof_blocked(self):
        for fields,key in (
            ({"owner":"usr_different"},"sent_other_formal_owner_conflict"),
            ({"mailbox":"mail_other"},"sent_different_mailbox_conflict")):
            with self.subTest(fields=fields):
                self.q.execute("DELETE FROM outbox")
                self.c.execute("DELETE FROM email_outbox")
                self.q.commit();self.c.commit()
                self.add(physical=physical_row(),
                         formal=formal_row(**fields))
                report=self.report()
                self.assertEqual(report["classifications"],{key:1})
                self.assertIn("cross_account_or_owner_mismatch",
                              report["migration_blockers"])

    def test_missing_owner_is_not_misreported_as_another_employee(self):
        self.add(physical=physical_row(),
                 formal=formal_row(owner=None))
        result=self.report()
        self.assertEqual(result["classifications"],
                         {"sent_missing_formal_owner":1})
        self.assertIn("formal_crm_owner_missing_needs_attribution",
                      result["migration_blockers"])
        self.assertNotIn("cross_account_or_owner_mismatch",
                         result["migration_blockers"])

    def test_sent_but_formal_status_failed_never_marked_as_delivered(self):
        self.add(physical=physical_row(),
                 formal=formal_row(state="delivery_unconfirmed"))
        self.assertEqual(self.report()["classifications"],
                         {"sent_formal_status_conflict":1})

    def test_duplicate_physical_smtp_message_id_denies_both_evidence_rows(self):
        self.add(physical=physical_row(),formal=formal_row())
        self.add(physical=physical_row(
            "EML-FICT-2",smtp="fake-smtp-1",msgid="fake-queue-2"),
            formal=formal_row("EML-FICT-2",
                             smtp="fake-smtp-1",msgid="fake-queue-2"))
        report=self.report()
        self.assertEqual(report["physical_sent_count"],2)
        self.assertEqual(report["exact_sent_evidence_count"],0)
        self.assertEqual(report["classifications"],
                         {"sent_smtp_message_id_not_unique":2})

    def test_duplicate_external_id_denies_ambiguous_job(self):
        self.add(physical=physical_row(),formal=formal_row())
        self.add(physical=physical_row())
        self.assertEqual(self.report()["classifications"],
                         {"sent_duplicate_or_missing_external_id":2})

    def test_cancelled_failed_and_pending_never_converted_to_sent(self):
        self.add(physical=physical_row(state="cancelled"),
                 formal=formal_row(state="cancelled"))
        self.add(physical=physical_row("EML-FICT-2",state="failed"),
                 formal=formal_row("EML-FICT-2",state="failed"))
        self.add(physical=physical_row("EML-FICT-3",state="pending"))
        report=self.report()
        self.assertEqual(report["physical_sent_count"],0)
        self.assertEqual(report["classifications"],{
            "nonterminal_or_unknown":1,
            "preserve_non_sent_no_replay":3})
        self.assertIn("pending_physical_jobs_keep_existing_scheduler",
                      report["migration_blockers"])

    def test_terminal_state_disagreement_needs_manual_review(self):
        self.add(physical=physical_row(state="failed"),
                 formal=formal_row(state="sent"))
        report=self.report()
        self.assertEqual(report["classifications"],{
            "physical_crm_terminal_conflict":1,
            "preserve_non_sent_no_replay":1})
        self.assertIn("terminal_status_disagreement_needs_human_review",
                      report["migration_blockers"])

    def test_incomplete_history_schema_never_claims_proof(self):
        self.q.execute("ALTER TABLE outbox RENAME TO old_outbox")
        self.q.execute("CREATE TABLE outbox(external_id TEXT,status TEXT)")
        self.q.commit()
        with self.assertRaises(HISTORY.HistoryProofError):
            self.report()

    def test_read_only_evidence_does_not_touch_either_database(self):
        self.add(physical=physical_row(),formal=formal_row())
        self.q.close();self.c.close()
        # Reopen only for read-only verification so file mtimes stay stable.
        self.q=sqlite3.connect(
            self.queue.resolve().as_uri()+"?mode=ro",uri=True)
        self.c=sqlite3.connect(
            self.crm.resolve().as_uri()+"?mode=ro",uri=True)
        self.c.execute("PRAGMA query_only=ON")
        before=(self.crm.stat().st_mtime_ns,self.queue.stat().st_mtime_ns)
        first=self.report();second=self.report()
        self.assertEqual(first,second)
        self.assertEqual((self.crm.stat().st_mtime_ns,
                          self.queue.stat().st_mtime_ns),before)


class FilePermissionGuardTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(prefix="m724_fake_permission_")
        self.addCleanup(temp.cleanup)
        self.queue=Path(temp.name)/"fake_queue.db"
        with sqlite3.connect(self.queue) as c:
            c.execute("CREATE TABLE outbox(status TEXT)")
            c.execute("INSERT INTO outbox VALUES ('sent')")
        os.chmod(self.queue,0o644)

    def test_check_only_does_not_chmod_and_apply_only_fchmod(self):
        before=PERMISSIONS.preflight(self.queue,expected=self.queue)
        self.assertTrue(before["needs_mode_hardening"])
        self.assertEqual(before["files"][str(self.queue)]["mode"],0o644)
        old=self.queue.stat()
        result=PERMISSIONS.harden(self.queue,expected=self.queue)
        self.assertTrue(result["queue_mode_private"])
        self.assertEqual(result["changed_files"],1)
        self.assertEqual(result["records_preserved"],1)
        self.assertEqual(self.queue.stat().st_mtime_ns,old.st_mtime_ns)
        self.assertEqual(self.queue.stat().st_ino,old.st_ino)
        self.assertEqual(PERMISSIONS.harden(
            self.queue,expected=self.queue)["changed_files"],0)

    def test_pending_queue_refuses_hardening_without_file_change(self):
        with sqlite3.connect(self.queue) as c:
            c.execute("INSERT INTO outbox VALUES ('pending')")
        with self.assertRaises(PERMISSIONS.QueuePermissionError):
            PERMISSIONS.harden(self.queue,expected=self.queue)
        self.assertEqual(self.queue.stat().st_mode & 0o777,0o644)

    def test_symlink_path_denied_even_if_it_points_to_a_real_queue(self):
        link=self.queue.with_name("fake_queue_alias.db")
        link.symlink_to(self.queue)
        with self.assertRaises(PERMISSIONS.QueuePermissionError):
            PERMISSIONS.harden(link,expected=link)
        self.assertEqual(self.queue.stat().st_mode & 0o777,0o644)

    def test_unexpected_file_permissions_and_user_identity_fail_closed(self):
        os.chmod(self.queue,0o777)
        with self.assertRaises(PERMISSIONS.QueuePermissionError):
            PERMISSIONS.harden(self.queue,expected=self.queue)
        os.chmod(self.queue,0o644)
        with patch.object(PERMISSIONS.os,"geteuid",return_value=os.geteuid()+1):
            with self.assertRaises(PERMISSIONS.QueuePermissionError):
                PERMISSIONS.preflight(self.queue,expected=self.queue)

    def test_wrong_exact_path_rejected_without_chmod(self):
        with self.assertRaises(PERMISSIONS.QueuePermissionError):
            PERMISSIONS.harden(self.queue,
                               expected=self.queue.parent/"wrong_queue.db")
        self.assertEqual(self.queue.stat().st_mode & 0o777,0o644)


if __name__=="__main__":
    unittest.main()
