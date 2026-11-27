"""Prove signed 4193 unknown delivery exits active queue without SMTP retry."""
import os
import tempfile
import unittest
from pathlib import Path

import db
import multi_sales_personal_4193_terminal_reconciler as REC


class SyntheticUnknownResultTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="crm_personal_unknown_")
        self.addCleanup(self.tmp.cleanup)
        self.database=Path(self.tmp.name)/"synthetic.sqlite3"
        self.c=db.get_conn(str(self.database))
        self.addCleanup(self.c.close)
        db.init_db(self.c)
        self.c.execute('''CREATE TABLE IF NOT EXISTS personal_email_handoff_intents(
            email_id TEXT PRIMARY KEY,sales_owner_user_id TEXT,mailbox_account_id TEXT,
            approved_content_hash TEXT,send_at_beijing TEXT,state TEXT,
            remote_msgid TEXT,created_at TEXT,changed_at TEXT)''')
        # Test-only synthetic owner/mailbox, without provisioning live users.
        self.c.execute('PRAGMA foreign_keys=OFF')
        self.id="EML-SYNTH-UNKNOWN"
        self.owner="usr_alex"
        self.account="mail_synth_alex"
        self.hash="a"*64
        self.msgid="<fictional-unknown@example.test>"
        self.c.execute("""INSERT INTO customers(id,name,status,created_at,updated_at)
           VALUES('CUS-SYNTH','Fictional example','待开发','2035-01-01','2035-01-01')""")
        self.c.execute("""INSERT INTO email_outbox
           (id,customer_id,to_addr,subject,body_text,send_at_beijing,
            status,approval_status,sales_owner_user_id,mailbox_account_id,
            transport_job_account_id,content_hash,approved_content_hash,
            email_mcp_msgid,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",(
            self.id,'CUS-SYNTH','nobody@example.test','Test','Synthetic body',
            '2035-01-01 11:00','scheduled','approved',
            self.owner,self.account,self.account,self.hash,self.hash,
            self.msgid,'2035-01-01','2035-01-01'))
        self.c.execute("""INSERT INTO personal_email_handoff_intents(
            email_id,sales_owner_user_id,mailbox_account_id,approved_content_hash,
            send_at_beijing,state,remote_msgid,created_at,changed_at)
            VALUES(?,?,?,?,?,'accepted',?,'2035-01-01','2035-01-01')""",
            (self.id,self.owner,self.account,self.hash,'2035-01-01 11:00',self.msgid))
        self.c.commit()
        self.c.execute('PRAGMA foreign_keys=ON')

    def receipt(self,**job_changes):
        job=dict(ok=True,external_id=self.id,request_hash=self.hash,
                 send_at_beijing='2035-01-01 11:00:00',status='delivery_unconfirmed',
                 msgid=self.msgid,smtp_status='delivery_unknown',sent_at=None)
        job.update(job_changes)
        return dict(ok=True,found=True,email_id=self.id,job=job)

    def call(self,**changes):
        return REC.apply_unknown(self.c,self.id,self.receipt(**changes),
            owner_user_id=self.owner,mailbox_account_id=self.account)

    def read(self):
        return dict(self.c.execute("SELECT * FROM email_outbox WHERE id=?",(self.id,)).fetchone())

    def test_proven_unknown_moves_to_terminal_no_business_sent(self):
        result=self.call()
        self.c.commit()
        self.assertEqual(result["status"],"delivery_unconfirmed")
        self.assertTrue(result["changed"])
        self.assertFalse(result["safe_to_auto_retry"])
        mail=self.read()
        self.assertEqual(mail["status"],"delivery_unconfirmed")
        self.assertEqual(mail["delivery_status"],"delivery_unconfirmed")
        self.assertEqual(mail["smtp_status"],"delivery_unknown")
        self.assertEqual(mail["approval_status"],"approved")
        self.assertIsNone(mail["sent_at"])
        self.assertIsNone(mail["smtp_message_id"])
        self.assertIsNone(mail["crm_event_id"])
        self.assertEqual(mail["needs_attention"],1)
        self.assertEqual(self.c.execute("SELECT state FROM personal_email_handoff_intents WHERE email_id=?",(self.id,)).fetchone()[0],"delivery_unknown")
        self.assertEqual(self.c.execute("SELECT count(*) FROM change_log WHERE actor=?",(REC.ACTOR,)).fetchone()[0],2)
        self.assertEqual(self.c.execute("SELECT count(*) FROM email_outbox WHERE status='scheduled'").fetchone()[0],0)
        replay=self.call()
        self.assertFalse(replay["changed"])
        self.assertEqual(self.c.execute("SELECT count(*) FROM change_log WHERE actor=?",(REC.ACTOR,)).fetchone()[0],2)

    def test_confirmed_smtp_tls_login_presend_is_terminal_failed(self):
        result=self.call(smtp_status='preflight_refused',
                         error='presend:smtp_connect')
        self.assertEqual(result['status'],'failed')
        self.assertEqual(self.read()['status'],'failed')
        self.assertEqual(self.read()['delivery_status'],'blocked_before_smtp')
        self.assertIn('SMTP 连接',self.read()['error'])
        self.assertIsNone(self.read()['sent_at'])

    def test_verified_before_smtp_refusal_is_failed_not_ambiguous(self):
        result=self.call(smtp_status='preflight_refused',
                         error='presend:approval_changed')
        self.c.commit()
        self.assertTrue(result['preflight_refused_no_smtp'])
        self.assertEqual(result['status'],'failed')
        self.assertFalse(result['safe_to_auto_retry'])
        mail=self.read()
        self.assertEqual(mail['status'],'failed')
        self.assertEqual(mail['delivery_status'],'blocked_before_smtp')
        self.assertEqual(mail['smtp_status'],'preflight_refused')
        self.assertIn('审批',mail['error'])
        self.assertIsNone(mail['sent_at'])
        self.assertIsNone(mail['crm_event_id'])
        self.assertEqual(self.c.execute("SELECT count(*) FROM email_outbox WHERE status='scheduled'").fetchone()[0],0)
        self.assertEqual(self.c.execute("SELECT state FROM personal_email_handoff_intents").fetchone()[0],'delivery_unknown')

    def test_forged_before_smtp_evidence_cannot_mark_failed(self):
        for raw in ('presend:unknown','presend:approval_changed;retry','smtp_result_ambiguous',''):
            with self.subTest(error=raw):
                with self.assertRaises(REC.TerminalReconcileRefused):
                    self.call(smtp_status='preflight_refused',error=raw)
        self.assertEqual(self.read()['status'],'scheduled')

    def test_smtp_accepted_but_sent_unverified_never_sticks_scheduled(self):
        result=self.call(smtp_status='accepted',
                         archive_status='unverified',
                         sent_at='2035-01-01 11:01:00',
                         smtp_message_id=self.msgid,
                         error='sent_archive_unverified')
        self.assertEqual(result['status'],'delivery_unconfirmed')
        row=self.read()
        self.assertEqual(row['delivery_status'],'smtp_accepted_archive_unverified')
        self.assertEqual(row['smtp_status'],'accepted')
        self.assertIsNone(row['crm_event_id'])
        self.assertIsNone(row['sent_at'])
        self.assertIn('Sent',row['error'])
        self.assertEqual(self.c.execute("SELECT count(*) FROM email_outbox WHERE status='scheduled'").fetchone()[0],0)

    def test_crash_after_claim_is_unknown_not_unsent(self):
        result=self.call(smtp_status='unknown_after_worker_restart',
                         error='smtp_outcome_not_proven')
        self.assertEqual(result['status'],'delivery_unconfirmed')
        self.assertFalse(result['preflight_refused_no_smtp'])
        self.assertEqual(self.read()['smtp_status'],'unknown_after_worker_restart')

    def test_fake_accepted_without_archive_metadata_rejected(self):
        with self.assertRaises(REC.TerminalReconcileRefused):
            self.call(smtp_status='accepted',sent_at='2035-01-01 11:01:00',
                      archive_status=None)
        self.assertEqual(self.read()['status'],'scheduled')

    def test_cancel_requested_does_not_become_cancelled(self):
        self.c.execute("UPDATE personal_email_handoff_intents SET state='cancel_requested'")
        self.c.commit()
        self.call()
        self.assertEqual(self.read()["status"],"delivery_unconfirmed")
        self.assertEqual(self.c.execute("SELECT state FROM personal_email_handoff_intents").fetchone()[0],"delivery_unknown")

    def test_rejects_tampered_account_hash_clock_or_nonterminal(self):
        cases=({'request_hash':'wrong'}, {'msgid':'other'}, {'send_at_beijing':'2035-01-01 11:01'},
               {'status':'sent'}, {'smtp_status':'accepted'}, {'sent_at':'2035-01-01'},
               {'external_id':'EML-OTHER'})
        for kw in cases:
            with self.subTest(kwargs=kw):
                with self.assertRaises(REC.TerminalReconcileRefused):
                    self.call(**kw)
        self.assertEqual(self.read()["status"],"scheduled")
        self.assertEqual(self.c.execute("SELECT count(*) FROM change_log WHERE actor=?",(REC.ACTOR,)).fetchone()[0],0)

    def test_rejects_unrelated_mailbox_and_handoff(self):
        with self.assertRaises(REC.TerminalReconcileRefused):
            REC.apply_unknown(self.c,self.id,self.receipt(),
                owner_user_id=self.owner,mailbox_account_id="other")
        self.c.execute("UPDATE personal_email_handoff_intents SET remote_msgid='<changed@fictional.example>'")
        self.c.commit()
        with self.assertRaises(REC.TerminalReconcileRefused):
            self.call()
        self.assertEqual(self.read()["status"],"scheduled")

    def test_existing_sent_or_cancelled_unchanged(self):
        for status in ("sent","cancelled","failed"):
            self.c.execute("UPDATE email_outbox SET status=? WHERE id=?",(status,self.id))
            self.c.commit()
            with self.assertRaises(REC.TerminalReconcileRefused):
                self.call()
            self.assertEqual(self.read()["status"],status)


if __name__=="__main__":
    unittest.main()
