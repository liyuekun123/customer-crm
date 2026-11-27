"""Synthetic-only post-cutover compatibility: new 4193 unknown != old 4192 hold."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
import multi_sales_step5_writer_stop as STOP


class CutoverTerminalProofTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='4193-stop-compat-')
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)/'customer-crm'
        self.runtime=self.root/'runtime'
        self.runtime.mkdir(parents=True)
        old=self.root.parent/'luoke-email-mcp'
        old.mkdir()
        with closing(sqlite3.connect(old/'lanjing_outbox.db')) as c:
            c.execute('CREATE TABLE outbox(status TEXT)')
        with closing(sqlite3.connect(self.runtime/'iris_email_outbox.db')) as c:
            c.execute('CREATE TABLE outbox(status TEXT)')
        work=self.root/'server/data'
        work.mkdir(parents=True)
        self.c=sqlite3.connect(work/'lanjing_crm.db')
        self.addCleanup(self.c.close)
        self.c.executescript("""CREATE TABLE email_outbox(
            id TEXT,status TEXT,approval_status TEXT,mailbox_account_id TEXT,
            sales_owner_user_id TEXT,transport_job_account_id TEXT,smtp_status TEXT,
            delivery_status TEXT, smtp_message_id TEXT,sent_at TEXT,crm_event_id TEXT,
            email_mcp_msgid TEXT,scheduled_at TEXT,approved_content_hash TEXT,
            content_hash TEXT,send_at_beijing TEXT,created_at TEXT,approved_at TEXT);
          CREATE TABLE personal_email_handoff_intents(
            email_id TEXT,state TEXT,sales_owner_user_id TEXT,mailbox_account_id TEXT,
            remote_msgid TEXT,approved_content_hash TEXT,send_at_beijing TEXT);
          CREATE TABLE mailbox_transport_profiles(
            mailbox_account_id TEXT,transport_key TEXT,status TEXT);
          CREATE TABLE change_log(
            entity TEXT,entity_id TEXT,field TEXT,actor TEXT,new_value TEXT,changed_at TEXT);
          CREATE TABLE email_account_sync_leases(lease_token TEXT,lease_expires_at INTEGER);
        """)
        self.cutoff="2026-11-07 21:56:00"
        self.c.execute("""INSERT INTO email_outbox VALUES (
          'EML-FAKE','delivery_unconfirmed','approved','mail_fake','usr_fake',
          'mail_fake','delivery_unknown','delivery_unconfirmed',NULL,NULL,NULL,
          '<synthetic@example.test>','2026-11-09 10:57','h','h',
          '2026-11-09 11:00','2026-11-09 10:00','2026-11-09 10:10')""")
        self.c.execute("""INSERT INTO personal_email_handoff_intents VALUES (
          'EML-FAKE','delivery_unknown','usr_fake','mail_fake',
          '<synthetic@example.test>','h','2026-11-09 11:00')""")
        self.c.execute("""INSERT INTO mailbox_transport_profiles VALUES
           ('mail_fake','http://127.0.0.1:4193','ready')""")
        self.c.execute("""INSERT INTO change_log VALUES (
           'email_outbox','EML-FAKE','status',
           '4193_signed_terminal_result_reconciler','delivery_unconfirmed',
           '2026-11-09 12:12:00')""")
        self.c.commit()

    def drained(self,post=True):
        return STOP._legacy_drained(self.runtime,allow_active_leases=True,
            post_cutover_approved_since=self.cutoff if post else None)

    def test_signed_4193_terminal_does_not_hold_restart(self):
        self.assertTrue(self.drained())
        self.assertFalse(self.drained(post=False))

    def test_missing_proof_or_old_4192_remains_held(self):
        changes=[
          ("UPDATE personal_email_handoff_intents SET state='cancel_requested'",
           "UPDATE personal_email_handoff_intents SET state='delivery_unknown'"),
          ("UPDATE email_outbox SET status='sent_archive_failed'",
           "UPDATE email_outbox SET status='delivery_unconfirmed'"),
          ("UPDATE email_outbox SET delivery_status=NULL",
           "UPDATE email_outbox SET delivery_status='delivery_unconfirmed'"),
          ("UPDATE email_outbox SET smtp_status=NULL",
           "UPDATE email_outbox SET smtp_status='delivery_unknown'"),
          ("UPDATE email_outbox SET transport_job_account_id=NULL",
           "UPDATE email_outbox SET transport_job_account_id='mail_fake'"),
          ("UPDATE mailbox_transport_profiles SET transport_key='http://127.0.0.1:4192'",
           "UPDATE mailbox_transport_profiles SET transport_key='http://127.0.0.1:4193'"),
          ("UPDATE change_log SET actor='arbitrary_user'",
           "UPDATE change_log SET actor='4193_signed_terminal_result_reconciler'"),
          ("UPDATE email_outbox SET approved_content_hash='changed'",
           "UPDATE email_outbox SET approved_content_hash='h'"),
          ("UPDATE email_outbox SET scheduled_at='2026-11-07 13:00'",
           "UPDATE email_outbox SET scheduled_at='2026-11-09 10:57'"),
          ("UPDATE email_outbox SET mailbox_account_id=NULL",
           "UPDATE email_outbox SET mailbox_account_id='mail_fake'")
        ]
        for sql,reset in changes:
            with self.subTest(sql=sql):
                # The verifier opens its own READ-ONLY SQLite connection;
                # committed synthetic mutations are needed to test it.
                self.c.execute(sql)
                self.c.commit()
                self.assertFalse(self.drained())
                self.c.execute(reset)
                self.c.commit()
                self.assertTrue(self.drained())
        with closing(sqlite3.connect(self.root.parent/'luoke-email-mcp/lanjing_outbox.db')) as old:
            old.execute("INSERT INTO outbox VALUES ('pending')")
            old.commit()
        self.assertFalse(self.drained())


if __name__=="__main__":unittest.main()
