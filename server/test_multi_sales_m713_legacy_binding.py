"""Fake physical 4192 health plus isolated synthetic legacy account registry."""
import datetime as dt
import sqlite3
import tempfile
import unittest
from pathlib import Path

import httpx
import multi_sales_legacy_mailbox_binding_m713 as BIND


class LegacyInboundFormalBindingTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(prefix="m713_binding_")
        self.addCleanup(tmp.cleanup)
        self.db=Path(tmp.name)/"fake.sqlite"
        self.now=dt.datetime(2026,11,4,14,5,0,tzinfo=BIND.SHANGHAI)
        with sqlite3.connect(self.db) as conn:
            conn.executescript("""
              CREATE TABLE channel_accounts (
                id TEXT PRIMARY KEY,company_id TEXT,channel TEXT,
                address_normalized TEXT,enabled INT,verification_status TEXT,
                health_status TEXT,verified_at TEXT);
              CREATE TABLE user_channel_bindings(
                user_id TEXT,account_id TEXT,active INT,permission TEXT);
              CREATE TABLE crm_users(id TEXT,role TEXT,status TEXT);
              CREATE TABLE mailbox_transport_profiles(
                mailbox_account_id TEXT, provider_type TEXT,imap_host TEXT,
                imap_port INT,smtp_host TEXT,smtp_port INT,
                transport_key TEXT,status TEXT,version INT);
              CREATE TABLE email_sync_state(
                scope TEXT, folder TEXT,uidvalidity TEXT,
                last_uid INT,last_sync_at TEXT,last_error TEXT);
              CREATE TABLE crm_sales_onboarding_audit(
                id TEXT,actor_user_id TEXT,subject_user_id TEXT,
                mailbox_account_id TEXT,event_type TEXT,details_json TEXT);
              CREATE TABLE email_outbox(id TEXT,status TEXT);
              INSERT INTO channel_accounts VALUES
                ('legacy','LANJING','email','alex@lanjingchemical.com',
                 0,'legacy_unverified','unknown',NULL);
              INSERT INTO user_channel_bindings VALUES('owner','legacy',1,'owner');
              INSERT INTO crm_users VALUES('owner','admin','active');
              INSERT INTO email_sync_state VALUES
                ('replies:INBOX:alex@lanjingchemical.com','INBOX','gen',43,
                 '2026-11-04 14:03:00',NULL),
                ('bounces:INBOX:alex@lanjingchemical.com','INBOX','gen',43,
                 '2026-11-04 14:03:00',NULL);
              INSERT INTO email_outbox VALUES('old-record','sent');
            """)

    def conn(self):
        return sqlite3.connect(self.db)

    def transport(self,**changes):
        response=dict(ok=True,service="lanjing-email",company_id="LANJING",
                      mailbox_id=BIND.MAILBOX,read_only=False,
                      outbound_enabled=True,scheduler_running=True)
        response.update(changes)
        return httpx.MockTransport(lambda request: httpx.Response(200,json=response))

    def test_readonly_check_does_not_alter_registered_data(self):
        with self.conn() as conn:
            result=BIND.inspect(conn,transport=self.transport(),now=self.now)
            self.assertTrue(result["ok"])
            self.assertFalse(result["writes_performed"])
            self.assertFalse(result["already_registered"])
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM mailbox_transport_profiles").fetchone()[0],0)
            self.assertEqual(conn.execute(
                "SELECT verification_status FROM channel_accounts").fetchone()[0],
                             "legacy_unverified")

    def test_inbound_only_binding_and_idempotent_recheck(self):
        with self.conn() as conn:
            result=BIND.activate(conn,actor_user_id="owner",
                                  transport=self.transport(),now=self.now)
            conn.commit()
            self.assertTrue(result["ok"])
            self.assertFalse(result["outbound_enabled"])
            self.assertFalse(result["worker_started"])
            self.assertFalse(result["already_bound"])
            self.assertEqual(conn.execute(
                "SELECT enabled,verification_status FROM channel_accounts").fetchone(),
                (0,"verified"))
            self.assertEqual(conn.execute(
                "SELECT status,transport_key FROM mailbox_transport_profiles").fetchone(),
                ("ready",BIND.ENDPOINT))
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM crm_sales_onboarding_audit").fetchone()[0],1)
            self.assertEqual(conn.execute(
                "SELECT id,status FROM email_outbox").fetchone(),("old-record","sent"))
            duplicate=BIND.activate(conn,actor_user_id="owner",
                                     transport=self.transport(),now=self.now)
            self.assertTrue(duplicate["already_bound"])
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM crm_sales_onboarding_audit").fetchone()[0],1)

    def test_bridge_identity_mismatch_rejected_without_write(self):
        for identity in ({"mailbox_id":"other@lanjingchemical.com"},
                         {"outbound_enabled":False},{"service":"unknown"},
                         {"company_id":"LUOKE"}):
            with self.subTest(identity=identity),self.conn() as conn:
                with self.assertRaises(BIND.LegacyBindingRefused):
                    BIND.activate(conn,actor_user_id="owner",
                        transport=self.transport(**identity),now=self.now)
                self.assertEqual(conn.execute(
                    "SELECT count(*) FROM mailbox_transport_profiles").fetchone()[0],0)

    def test_stale_or_failed_scans_do_not_prove_imap_auth(self):
        for change in ("stale","error","generation"):
            with self.subTest(change=change),self.conn() as conn:
                if change=="stale":
                    conn.execute("UPDATE email_sync_state SET last_sync_at='2026-11-04 11:00:00'")
                elif change=="error":
                    conn.execute("UPDATE email_sync_state SET last_error='network failed'")
                else:
                    conn.execute("UPDATE email_sync_state SET uidvalidity='different' WHERE scope LIKE 'replies:%'")
                with self.assertRaises(BIND.LegacyBindingRefused):
                    BIND.inspect(conn,transport=self.transport(),now=self.now)
                conn.rollback()

    def test_owner_mismatch_or_ambiguous_owner_rejected(self):
        with self.conn() as conn:
            with self.assertRaises(BIND.LegacyBindingRefused):
                BIND.activate(conn,actor_user_id="other",
                              transport=self.transport(),now=self.now)
            conn.execute("INSERT INTO crm_users VALUES('second','admin','active')")
            conn.execute(
                "INSERT INTO user_channel_bindings VALUES('second','legacy',1,'owner')")
            with self.assertRaises(BIND.LegacyBindingRefused):
                BIND.activate(conn,actor_user_id="owner",
                              transport=self.transport(),now=self.now)


if __name__=="__main__":
    unittest.main()
