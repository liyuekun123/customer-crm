"""Shared M712 Keychain provisioning: fake data, fake Keychain, no real writes."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import provision_mailbox_imap_attestation_m712 as PROVISION
import multi_sales_imap_attestation_m710 as SIGN


class MailboxProvisionTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.db=self.root/"fake.sqlite"
        self.pins=self.root/"pins.json"
        with sqlite3.connect(self.db) as conn:
            conn.executescript("""
              CREATE TABLE channel_accounts(
                id TEXT,company_id TEXT,channel TEXT,address_normalized TEXT,
                enabled INTEGER,verification_status TEXT);
              CREATE TABLE user_channel_bindings(
                account_id TEXT,user_id TEXT,active INTEGER,permission TEXT);
              CREATE TABLE crm_users(id TEXT,status TEXT,role TEXT);
              CREATE TABLE mailbox_transport_profiles(
                mailbox_account_id TEXT,status TEXT,transport_key TEXT);
              INSERT INTO channel_accounts VALUES(
                'mail_alex','LANJING','email','alex@lanjingchemical.com',
                0,'legacy_unverified');
              INSERT INTO user_channel_bindings VALUES('mail_alex','alex',1,'owner');
              INSERT INTO crm_users VALUES('alex','active','admin');
              INSERT INTO mailbox_transport_profiles VALUES(
                'mail_alex','ready','http://127.0.0.1:4192');
            """)
        scope=patch.multiple(PROVISION,DB=self.db,PUBLIC=self.pins)
        scope.start()
        self.addCleanup(scope.stop)

    def test_unverified_mailbox_is_never_provisioned(self):
        with patch.object(PROVISION.KEYCHAIN,"read_seed") as read:
            with self.assertRaises(RuntimeError):
                PROVISION.install("alex@lanjingchemical.com",4192)
            read.assert_not_called()
        self.assertFalse(self.pins.exists())

    def test_verified_account_provisions_once_and_preserves_other_pins(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "UPDATE channel_accounts SET enabled=1, verification_status='verified'")
        self.pins.write_text(json.dumps({
            "version":SIGN.VERSION,"accounts":{"mail_iris":"fake-existing-iris-pin"},
            "required_accounts":["mail_iris"]}))
        secrets={}
        def read(service,account):
            return secrets.get((service,account))
        def save(service,account,seed):
            secrets[(service,account)]=seed
        with patch.object(PROVISION.KEYCHAIN,"read_seed",side_effect=read),\
             patch.object(PROVISION,"_store_seed",side_effect=save) as store:
            first=PROVISION.install("alex@lanjingchemical.com",4192)
            second=PROVISION.install("alex@lanjingchemical.com",4192)
        self.assertEqual(first["account_id"],"mail_alex")
        self.assertTrue(first["keychain_created"])
        self.assertFalse(second["keychain_created"])
        self.assertFalse(first["enforcement_enabled"])
        self.assertEqual(first["key_id"],second["key_id"])
        store.assert_called_once()
        policy=json.loads(self.pins.read_text())
        self.assertEqual(policy["required_accounts"],["mail_iris"])
        self.assertEqual(policy["accounts"]["mail_iris"],"fake-existing-iris-pin")
        self.assertEqual(SIGN.key_id(policy["accounts"]["mail_alex"]),
                         first["key_id"])

    def test_inbound_only_verified_mailbox_does_not_require_outbound_flag(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "UPDATE channel_accounts SET verification_status='verified',enabled=0")
        self.assertEqual(
            PROVISION.current_account("alex@lanjingchemical.com",4192),"mail_alex")

    def test_owner_or_endpoint_change_blocks_install(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "UPDATE channel_accounts SET enabled=1, verification_status='verified'")
            conn.execute(
                "UPDATE mailbox_transport_profiles SET transport_key='http://127.0.0.1:4193'")
        with self.assertRaises(RuntimeError):
            PROVISION.current_account("alex@lanjingchemical.com",4192)
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "UPDATE mailbox_transport_profiles SET transport_key='http://127.0.0.1:4192'")
            conn.execute("INSERT INTO crm_users VALUES('another','active','sales')")
            conn.execute(
                "INSERT INTO user_channel_bindings VALUES('mail_alex','another',1,'owner')")
        with self.assertRaises(RuntimeError):
            PROVISION.current_account("alex@lanjingchemical.com",4192)


if __name__=="__main__":
    unittest.main()
