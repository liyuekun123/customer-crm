"""M713: synthetic two-account cutover and non-overlapping Workers."""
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
import multi_sales_legacy_imap_cutover_m713 as CUTOVER
import multi_sales_inbound_worker as WORKER
import email_reply_sync as REPLIES
import email_bounce_sync as BOUNCES


class LegacyMailboxCutoverTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m713_fake_")
        self.addCleanup(self.tmp.cleanup)
        self.db=Path(self.tmp.name)/"fake.sqlite"
        self.public=Path(self.tmp.name)/"pins.json"
        private=Ed25519PrivateKey.generate()
        seed=private.private_bytes(
            serialization.Encoding.Raw,serialization.PrivateFormat.Raw,
            serialization.NoEncryption())
        self.public.write_text(json.dumps({
            "version":SIGN.VERSION,
            "accounts":{"mail_alex":SIGN.public_key_b64(seed)},
            "required_accounts":["mail_alex"]}))
        with sqlite3.connect(self.db) as conn:
            conn.executescript("""
              CREATE TABLE channel_accounts (
                id TEXT,company_id TEXT,channel TEXT,address_normalized TEXT,
                enabled INT,verification_status TEXT);
              CREATE TABLE mailbox_transport_profiles(
                mailbox_account_id TEXT, status TEXT, transport_key TEXT);
              CREATE TABLE crm_users(
                id TEXT, username TEXT, role TEXT, status TEXT);
              CREATE TABLE user_channel_bindings(
                user_id TEXT,account_id TEXT,active INT,permission TEXT);
              CREATE TABLE email_sync_state(
                scope TEXT,folder TEXT,uidvalidity TEXT,last_uid INT);
              CREATE TABLE email_account_sync_cursors(
                account_id TEXT,stream TEXT,folder TEXT,uidvalidity TEXT,last_uid INT);
              INSERT INTO channel_accounts VALUES
                ('mail_alex','LANJING','email','alex@lanjingchemical.com',1,'verified'),
                ('mail_iris','LANJING','email','iris@lanjingchemical.com',1,'verified');
              INSERT INTO mailbox_transport_profiles VALUES
                ('mail_alex','ready','http://127.0.0.1:4192'),
                ('mail_iris','ready','http://127.0.0.1:4193');
              INSERT INTO crm_users VALUES
                ('admin','alexli','admin','active'),
                ('seller','iris@lanjingchemical.com','sales','active');
              INSERT INTO user_channel_bindings VALUES
                ('admin','mail_alex',1,'owner'),('seller','mail_iris',1,'owner');
              INSERT INTO email_sync_state VALUES
                ('replies:INBOX:alex@lanjingchemical.com','INBOX','gen-a',43),
                ('bounces:INBOX:alex@lanjingchemical.com','INBOX','gen-a',43);
            """)
        env=patch.dict(os.environ,{
            "CRM_MAILBOX_ID":"alex@lanjingchemical.com",
            "CRM_LEGACY_INBOUND_CUTOVER_ACCOUNT_ID":"mail_alex",
            "CRM_MULTI_INBOUND_ACCOUNT_IDS":"mail_alex,mail_iris",
            "CRM_MULTI_INBOUND_APPLY_ENABLED":"1",
            "CRM_MULTI_INBOUND_WORKER_ENABLED":"1",
            "CRM_NATIVE_EMPLOYEE_ROUTING":"1",
            "CRM_MULTI_USER_AUTH":"0",
            "CRM_ACTIVE_COMPANY":"LANJING",
            "CRM_MULTI_INBOUND_STREAMS":"replies,bounces",
            "CRM_LEGACY_OUTBOUND_QUEUE_PROVENANCE_ENABLED":"1",
            "LANJING_IMAP_TRUSTED_KEYS_FILE":str(self.public),
            "EMAIL_REPLY_FOLDER":"INBOX","EMAIL_BOUNCE_FOLDER":"INBOX"})
        env.start()
        self.addCleanup(env.stop)

    def conn(self):
        connection=sqlite3.connect(self.db)
        connection.row_factory=sqlite3.Row
        return connection

    def seed_mock_cursors(self,*,replies=43,bounces=43,generation="gen-a"):
        with self.conn() as conn:
            conn.execute("DELETE FROM email_account_sync_cursors")
            conn.executemany("INSERT INTO email_account_sync_cursors VALUES(?,?,?,?,?)",
              [("mail_alex","replies","INBOX",generation,replies),
               ("mail_alex","bounces","INBOX",generation,bounces)])

    def assess(self):
        with self.conn() as conn:
            return CUTOVER.assess(conn,"mail_alex")

    def test_existing_production_shape_must_not_switch_without_cursors(self):
        status=self.assess()
        self.assertFalse(status["ok"])
        self.assertIn("replies_cursor_handoff_unverified",status["reasons"])
        self.assertIn("bounces_cursor_handoff_unverified",status["reasons"])
        self.assertFalse(CUTOVER.permit_personal_worker(self.conn,"mail_alex"))
        self.assertTrue(CUTOVER.permit_personal_worker(self.conn,"mail_iris"))
        self.assertFalse(CUTOVER.current_legacy_cutover_active(self.conn))
        # M714: after an explicit cutover attempt, FAIL CLOSED. The old
        # scanner cannot resume merely because the new cursor is missing.
        self.assertTrue(CUTOVER.legacy_scanner_frozen())
        with patch.object(REPLIES,"get_conn",side_effect=self.conn),\
             patch.object(BOUNCES,"get_conn",side_effect=self.conn):
            self.assertEqual(REPLIES.sync_once()["blocked"],
                             "signed_account_inbound_cutover")
            self.assertEqual(BOUNCES.sync_once()["blocked"],
                             "signed_account_inbound_cutover")
            self.assertEqual(BOUNCES.retry_due_once()["blocked"],
                             "signed_account_inbound_cutover")
            self.assertEqual(BOUNCES.finalize_ready_once()["blocked"],
                             "signed_account_inbound_cutover")

    def test_verified_inbound_only_account_is_eligible_without_smtp_grant(self):
        with self.conn() as conn:
            conn.execute("UPDATE channel_accounts SET enabled=0 WHERE id='mail_alex'")
        self.seed_mock_cursors()
        self.assertTrue(self.assess()["ok"])
        with patch.object(WORKER,"run_one",side_effect=lambda **kw: {
                "account_id":kw["account_id"],"stream":kw["stream"]}) as mock:
            result=WORKER.tick(conn_factory=self.conn)
        self.assertEqual({x["account_id"] for x in result},
                         {"mail_alex","mail_iris"})

    def test_older_or_wrong_generation_cursor_is_not_safe(self):
        self.seed_mock_cursors(replies=42)
        self.assertIn("replies_cursor_handoff_unverified",self.assess()["reasons"])
        self.seed_mock_cursors(generation="gen-other")
        self.assertIn("bounces_cursor_handoff_unverified",self.assess()["reasons"])

    def test_signed_policy_and_authorized_worker_are_required(self):
        self.seed_mock_cursors()
        self.assertTrue(self.assess()["ok"])
        policy=json.loads(self.public.read_text())
        policy["required_accounts"]=[]
        self.public.write_text(json.dumps(policy))
        self.assertIn("signed_service_not_strictly_required",self.assess()["reasons"])
        policy["required_accounts"]=["mail_alex"]
        self.public.write_text(json.dumps(policy))
        with patch.dict(os.environ,{"CRM_MULTI_INBOUND_ACCOUNT_IDS":"mail_iris"}):
            self.assertIn("account_not_in_worker_allowlist",self.assess()["reasons"])
        with patch.dict(os.environ,{"CRM_MULTI_INBOUND_WORKER_ENABLED":"0"}):
            self.assertIn("native_worker_not_commissioned",self.assess()["reasons"])
        with patch.dict(os.environ,{
                "CRM_LEGACY_OUTBOUND_QUEUE_PROVENANCE_ENABLED":"0"}):
            self.assertIn("legacy_outbound_queue_provenance_not_commissioned",
                          self.assess()["reasons"])

    def test_unverified_owner_or_wrong_physical_route_cannot_cutover(self):
        self.seed_mock_cursors()
        with self.conn() as conn:
            conn.execute(
                "UPDATE channel_accounts SET verification_status='unverified' WHERE id='mail_alex'")
        self.assertIn(
            "legacy_physical_mailbox_binding_not_verified",self.assess()["reasons"])
        with self.conn() as conn:
            conn.execute(
                "UPDATE channel_accounts SET verification_status='verified' WHERE id='mail_alex'")
            conn.execute("UPDATE mailbox_transport_profiles SET transport_key='http://127.0.0.1:4193' WHERE mailbox_account_id='mail_alex'")
        self.assertIn(
            "legacy_physical_mailbox_binding_not_verified",self.assess()["reasons"])

    def test_only_complete_handoff_stops_old_scanners_before_imap(self):
        self.seed_mock_cursors()
        self.assertTrue(CUTOVER.current_legacy_cutover_active(self.conn))
        self.assertTrue(CUTOVER.permit_personal_worker(self.conn,"mail_alex"))
        with patch.object(REPLIES,"get_conn",side_effect=self.conn),\
             patch.object(BOUNCES,"get_conn",side_effect=self.conn):
            a=REPLIES.sync_once()
            b=BOUNCES.sync_once()
        self.assertEqual(a["blocked"],"signed_account_inbound_cutover")
        self.assertEqual(b["blocked"],"signed_account_inbound_cutover")
        self.assertEqual(a["checked"],0)
        self.assertEqual(b["checked"],0)

    def test_step5_unified_alex_worker_requires_full_signed_runtime_readiness(self):
        from scripts.verify_step5_runtime_ready import status as readiness
        with self.conn() as conn:
            conn.execute("""UPDATE mailbox_transport_profiles SET
                transport_key='http://127.0.0.1:4193'
                WHERE mailbox_account_id='mail_alex'""")
        flags={
            "CRM_LEGACY_INBOUND_CUTOVER_ACCOUNT_ID":"",
            "LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED":"1",
            "LANJING_4193_STEP4_INBOUND_TRANSPORT_ENABLED":"1",
            "EMAIL_MCP_HTTP_URL":"http://127.0.0.1:4193",
        }
        with patch.dict(os.environ,flags), \
             patch("scripts.verify_step5_runtime_ready.status",
                   return_value="ready") as status:
            self.assertTrue(CUTOVER.permit_personal_worker(self.conn,"mail_alex"))
            status.assert_called_once()
            with patch("scripts.verify_step5_runtime_ready.status",
                       return_value="hold"):
                self.assertFalse(CUTOVER.permit_personal_worker(self.conn,"mail_alex"))
            with patch.dict(os.environ,{"EMAIL_MCP_HTTP_URL":
                                        "http://127.0.0.1:4192"}):
                self.assertFalse(CUTOVER.permit_personal_worker(self.conn,"mail_alex"))
            with patch.dict(os.environ,{"CRM_MULTI_INBOUND_ACCOUNT_IDS":"mail_iris"}):
                self.assertFalse(CUTOVER.permit_personal_worker(self.conn,"mail_alex"))
            with patch.dict(os.environ,{"CRM_LEGACY_INBOUND_CUTOVER_ACCOUNT_ID":
                                        "mail_alex"}):
                self.assertFalse(CUTOVER.permit_personal_worker(self.conn,"mail_alex"))

    def test_worker_blocks_alex_before_creating_lease_until_cutover_ready(self):
        self.assertTrue(WORKER.enabled())
        result=WORKER.run_one(
            owner_user_id="admin",account_id="mail_alex",stream="replies",
            conn_factory=self.conn)
        self.assertEqual(result["status"],"legacy_mailbox_cutover_not_ready")
        with self.conn() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM email_account_sync_cursors").fetchone()[0],0)

    def test_admin_and_sales_are_both_eligible_for_worker_selection(self):
        with patch.object(WORKER,"run_one",side_effect=lambda **kw: {
                "account_id":kw["account_id"],"stream":kw["stream"]}) as mock:
            result=WORKER.tick(conn_factory=self.conn)
        self.assertEqual(len(result),4)
        self.assertEqual({x["account_id"] for x in result},
                         {"mail_alex","mail_iris"})
        self.assertEqual(mock.call_count,4)


if __name__=="__main__":
    unittest.main()
