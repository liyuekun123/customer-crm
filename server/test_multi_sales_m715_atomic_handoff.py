"""M715 exclusively synthetic dual-stream handoff, crash and restart tests."""
import datetime as dt
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization

import multi_sales_imap_attestation_m710 as SIGN
import multi_sales_legacy_imap_handoff_m715 as CUT
import multi_sales_legacy_imap_cutover_m713 as FENCE
from scripts import handoff_alex_imap_m715 as CLI


class AtomicDualCursorTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(prefix="m715_fake_only_")
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.sqlite=self.root/"crm.sqlite"
        self.pins=self.root/"public.json"
        self.marker=self.root/"alex.active"
        self.now=dt.datetime(2026,11,4,15,0,0,tzinfo=CUT.SHANGHAI)
        def public():
            key=Ed25519PrivateKey.generate()
            seed=key.private_bytes(
                serialization.Encoding.Raw,serialization.PrivateFormat.Raw,
                serialization.NoEncryption())
            return SIGN.public_key_b64(seed)
        self.iris="mail_fake_iris"
        self.pins.write_text(json.dumps({
            "version":SIGN.VERSION,
            "accounts":{self.iris:public(),CUT.ACCOUNT:public()},
            "required_accounts":[self.iris]}))
        with sqlite3.connect(self.sqlite) as c:
            c.executescript("""
              CREATE TABLE channel_accounts(
                 id TEXT,company_id TEXT,channel TEXT,address_normalized TEXT,
                 enabled INT,verification_status TEXT);
              CREATE TABLE mailbox_transport_profiles(
                 mailbox_account_id TEXT,status TEXT,transport_key TEXT);
              CREATE TABLE user_channel_bindings(
                 account_id TEXT,user_id TEXT,active INT,permission TEXT);
              CREATE TABLE crm_users(id TEXT,status TEXT,role TEXT);
              CREATE TABLE email_sync_state(
                 scope TEXT,folder TEXT,uidvalidity TEXT,last_uid INTEGER,
                 last_sync_at TEXT,last_error TEXT);
              CREATE TABLE email_account_sync_cursors(
                 account_id TEXT,stream TEXT,folder TEXT,uidvalidity TEXT,
                 last_uid INTEGER,last_sync_at TEXT,last_error TEXT,
                 updated_at TEXT,
                 PRIMARY KEY(account_id,stream,folder));
              CREATE TABLE email_account_sync_leases(
                 account_id TEXT,stream TEXT,folder TEXT,lease_token TEXT,
                 lease_expires_at INTEGER);
              CREATE TABLE email_outbox(
                 id TEXT,status TEXT);
              CREATE TABLE email_inbound(
                 id TEXT,customer_id TEXT);
              INSERT INTO channel_accounts VALUES
                 ('mail_alex_lanjing','LANJING','email',
                  'alex@lanjingchemical.com',0,'verified'),
                 ('mail_fake_iris','LANJING','email',
                  'iris@lanjingchemical.com',0,'verified');
              INSERT INTO mailbox_transport_profiles VALUES
                 ('mail_alex_lanjing','ready','http://127.0.0.1:4192');
              INSERT INTO crm_users VALUES('usr_alex','active','admin');
              INSERT INTO user_channel_bindings VALUES
                 ('mail_alex_lanjing','usr_alex',1,'owner');
              INSERT INTO email_sync_state VALUES
                 ('replies:INBOX:alex@lanjingchemical.com','INBOX',
                   'gen-22',43,'2026-11-04 14:59:00',NULL),
                 ('bounces:INBOX:alex@lanjingchemical.com','INBOX',
                   'gen-22',41,'2026-11-04 14:59:05',NULL);
              INSERT INTO email_outbox VALUES('EML-TEST','sent');
              INSERT INTO email_inbound VALUES('INB-TEST','cust-fixture');
            """)
        env=patch.dict(os.environ,{
            "CRM_MAILBOX_ID":CUT.MAIL,
            "CRM_LEGACY_INBOUND_CUTOVER_ACCOUNT_ID":"",
        })
        env.start();self.addCleanup(env.stop)

    def conn(self):
        return sqlite3.connect(self.sqlite)

    def inspect(self):
        with self.conn() as conn:
            return CUT.inspect(
                conn,pin_path=self.pins,marker_path=self.marker,
                now=self.now,physical_signing_ready=True)

    def apply(self,*,stopped=True,decision=True):
        with self.conn() as conn:
            return CUT.apply_offline(
                conn,pin_path=self.pins,marker_path=self.marker,
                now=self.now,confirmed_stopped=stopped,
                backup_decision_recorded=decision,
                physical_signing_ready=True)

    def test_readonly_preflight_does_not_change_any_customer_or_cursor(self):
        report=self.inspect()
        self.assertTrue(report["ready_for_stopped_service_handoff"])
        self.assertEqual(report["streams"]["replies"]["last_uid"],43)
        self.assertEqual(report["streams"]["bounces"]["last_uid"],41)
        self.assertEqual(report["alex_signature_pin_id"],SIGN.key_id(
            json.loads(self.pins.read_text())["accounts"][CUT.ACCOUNT]))
        self.assertFalse(self.marker.exists())
        with self.conn() as conn:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM email_account_sync_cursors").fetchone()[0],0)

    def test_disallows_production_write_without_stop_or_owner_decision(self):
        with self.assertRaises(CUT.HandoffRefused):
            self.apply(stopped=False)
        with self.assertRaises(CUT.HandoffRefused):
            self.apply(decision=False)
        self.assertFalse(self.marker.exists())

    def test_atomic_transfer_preserves_both_legacy_cursors_and_iris_pin(self):
        result=self.apply()
        self.assertTrue(result["activation_marker_created"])
        self.assertEqual(self.marker.read_text().strip(),CUT.MARKER_TEXT)
        policy=json.loads(self.pins.read_text())
        self.assertEqual(policy["required_accounts"],[self.iris,CUT.ACCOUNT])
        with self.conn() as conn:
            rows=conn.execute(
                """SELECT stream,uidvalidity,last_uid
                   FROM email_account_sync_cursors WHERE account_id=?
                   ORDER BY stream""",(CUT.ACCOUNT,)).fetchall()
            self.assertEqual(rows,[("bounces","gen-22",41),
                                   ("replies","gen-22",43)])
            old=conn.execute(
                """SELECT scope,last_uid FROM email_sync_state
                   ORDER BY scope""").fetchall()
            self.assertEqual([row[1] for row in old],[41,43])
            self.assertEqual(conn.execute(
                "SELECT id,status FROM email_outbox").fetchone(),
                ("EML-TEST","sent"))
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM email_inbound").fetchone()[0],1)
        with self.assertRaises(CUT.HandoffRefused):
            self.apply()

    def test_second_stream_failure_rolls_back_first_stream_and_no_marker(self):
        with self.conn() as conn:
            conn.execute("""
                CREATE TRIGGER reject_bounces BEFORE INSERT
                ON email_account_sync_cursors
                WHEN NEW.stream='bounces'
                BEGIN SELECT RAISE(ABORT,'simulated disk/write failure'); END""")
        with self.assertRaises(sqlite3.Error):
            self.apply()
        self.assertFalse(self.marker.exists())
        with self.conn() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM email_account_sync_cursors").fetchone()[0],0)
        # Installing an additional REQUIRED public key alone never starts
        # new Alex processing or stops old scanning.
        self.assertTrue(SIGN.signing_required(self.pins,CUT.ACCOUNT))
        self.assertFalse(FENCE.legacy_scanner_frozen(self.conn))

    def test_crash_after_commit_can_restore_only_marker_no_cursor_rewind(self):
        real=CUT._atomic_text
        def fail_marker(path,data):
            if path==self.marker:
                raise OSError("simulated crash after SQLite commit")
            return real(path,data)
        with patch.object(CUT,"_atomic_text",side_effect=fail_marker):
            with self.assertRaises(OSError):
                self.apply()
        self.assertFalse(self.marker.exists())
        # Durable new account cursor suppresses the old global scanner even
        # if the activation marker / launchd flag was never installed.
        self.assertTrue(FENCE.legacy_scanner_frozen(self.conn))
        with self.conn() as conn:
            restored=CUT.resume_marker_offline(
                conn,pin_path=self.pins,marker_path=self.marker,
                confirmed_stopped=True,backup_decision_recorded=True,
                physical_signing_ready=True)
            self.assertTrue(restored["marker_restored"])
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM email_account_sync_cursors").fetchone()[0],2)
        self.assertEqual(self.marker.read_text().strip(),CUT.MARKER_TEXT)

    def test_generation_mismatch_rejects_without_policy_or_cursor_change(self):
        with self.conn() as conn:
            conn.execute("UPDATE email_sync_state SET uidvalidity='other-gen' "
                         "WHERE scope LIKE 'bounces:%'")
        with self.assertRaises(CUT.HandoffRefused):
            self.apply()
        self.assertFalse(self.marker.exists())
        self.assertFalse(SIGN.signing_required(self.pins,CUT.ACCOUNT))

    def test_stale_or_failed_sync_refuses_unverified_handoff(self):
        for sql in (
            "UPDATE email_sync_state SET last_error='failed IMAP'",
            "UPDATE email_sync_state SET last_sync_at='2026-11-03 12:00:00'",
        ):
            with self.conn() as conn:
                conn.execute(sql)
                with self.assertRaises(CUT.HandoffRefused):
                    CUT.inspect(conn,pin_path=self.pins,marker_path=self.marker,
                                now=self.now,physical_signing_ready=True)
                conn.rollback()

    def test_ambiguous_owner_and_inflight_worker_rejected(self):
        with self.conn() as conn:
            conn.execute("INSERT INTO crm_users VALUES('other','active','sales')")
            conn.execute("INSERT INTO user_channel_bindings VALUES "
                         "('mail_alex_lanjing','other',1,'owner')")
            with self.assertRaises(CUT.HandoffRefused):
                CUT.inspect(conn,pin_path=self.pins,marker_path=self.marker,
                            now=self.now,physical_signing_ready=True)
            conn.rollback()
            conn.execute("INSERT INTO email_account_sync_leases VALUES "
                         "('mail_fake_iris','replies','INBOX','live-token',9999999999)")
            with self.assertRaises(CUT.HandoffRefused):
                CUT.inspect(conn,pin_path=self.pins,marker_path=self.marker,
                            now=self.now,physical_signing_ready=True)

    def test_alex_reseed_refused_when_any_personal_cursor_exists(self):
        with self.conn() as conn:
            conn.execute("""INSERT INTO email_account_sync_cursors
                VALUES('mail_alex_lanjing','replies','INBOX','gen-22',43,
                       NULL,NULL,'2026-11-04')""")
        self.assertTrue(FENCE.legacy_scanner_frozen(self.conn))
        with self.assertRaises(CUT.HandoffRefused):
            self.apply()

    def test_iris_cursor_alone_does_not_freeze_alex_old_scanner(self):
        with self.conn() as conn:
            conn.execute("""INSERT INTO email_account_sync_cursors
                VALUES('mail_fake_iris','replies','INBOX','iris-gen',11,
                       NULL,NULL,'2026-11-04')""")
        self.assertFalse(FENCE.legacy_scanner_frozen(self.conn))

    def test_service_unloaded_checks_launchd_pid_orphan_and_port(self):
        good=dict(launchctl="PID\tStatus\tLabel\n",
                  processes="123 other-program\n",port_reachable=False)
        self.assertTrue(CLI._service_unloaded(**good))
        for changes in (
            {"launchctl":"98011\t0\tcom.luoke.customercrm"},
            {"launchctl":"-\t0\tcom.luoke.customercrm"},
            {"processes":"100 python -m uvicorn server.app:app --port 4180"},
            {"port_reachable":True},
        ):
            with self.subTest(changes=changes):
                self.assertFalse(CLI._service_unloaded(**{**good,**changes}))


if __name__=="__main__":
    unittest.main()
