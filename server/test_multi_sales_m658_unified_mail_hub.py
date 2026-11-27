"""4193 owner-bound multi-mailbox shadow registry, fictional only.

No SMTP, IMAP, credential reads, production DB access or business mutations.
"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

import db
import iris_email_bridge as BRIDGE
import multi_sales_mail_hub_m658 as HUB

KEY=b"fake-hub-key-for-synthetic-tests-123456789012345"
TS=1800000000


class Unified4193MailboxTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="m658_fake_mail_hub_")
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/"fictional.db"
        self.conn=sqlite3.connect(self.path)
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        # db.init_db already seeds the synthetic Alex admin.
        for uid,user,role in (
                ("usr_iris","iris@lanjingchemical.com","sales"),
                ("usr_new","new.employee@example.test","sales")):
            self.conn.execute("""INSERT INTO crm_users(id,username,display_name,role,status)
              VALUES(?,?,? ,?,'active')""",(uid,user,user,role))
        for uid,aid,mail,port in (
                ("usr_alex","mail_alex_lanjing","alex@lanjingchemical.com",4192),
                ("usr_iris","mail_iris","iris@lanjingchemical.com",4193),
                ("usr_new","mail_new","new.employee@example.test",4193)):
            if uid!="usr_alex":
                self.conn.execute("""INSERT INTO channel_accounts(id,company_id,channel,
                    address_normalized,verification_status,enabled)
                    VALUES(?,'LANJING','email',?,'unverified',0)""",(aid,mail))
                self.conn.execute("""INSERT INTO user_channel_bindings
                    (user_id,account_id,permission,is_default,active)
                    VALUES(?,?,'owner',1,1)""",(uid,aid))
            self.conn.execute("""INSERT INTO mailbox_transport_profiles
                (mailbox_account_id,transport_key,status)
                VALUES(?,?,'unconfigured')""",(aid,f"http://127.0.0.1:{port}"))
        self.conn.commit()
        self.addCleanup(self.conn.close)
        self.mock_db=patch.object(BRIDGE,"CRM_DB",self.path)
        self.mock_db.start()
        self.addCleanup(self.mock_db.stop)

    def headers(self,account,actor,now=TS):
        return HUB.signed_headers(account,actor,timestamp=now,key=KEY)

    def test_all_three_accounts_resolve_on_4193_without_touching_alex(self):
        alex=HUB.inspect_readonly(self.path,"usr_alex","mail_alex_lanjing")
        iris=HUB.inspect_readonly(self.path,"usr_iris","mail_iris",
                                  iris_source_running=True)
        new=HUB.inspect_readonly(self.path,"usr_new","mail_new")
        for data in (alex,iris,new):
            self.assertEqual(data["hub_port"],4193)
            self.assertTrue(data["hub_registered"])
            self.assertTrue(data["queue_isolated"])
            self.assertFalse(data["can_send"])
            self.assertFalse(data["outbound_enabled"])
            self.assertTrue(data["read_only"])
        self.assertEqual(len({x["queue_slot"] for x in (alex,iris,new)}),3)
        self.assertEqual(alex["compatibility_mode"],"legacy_4192_not_migrated")
        self.assertTrue(alex["migration_required"])
        self.assertFalse(alex["worker_running"])
        self.assertEqual(iris["compatibility_mode"],"iris_compatibility_worker")
        self.assertTrue(iris["worker_running"])
        self.assertFalse(iris["migration_required"])
        self.assertEqual(new["compatibility_mode"],"awaiting_isolated_mail_worker")
        self.assertFalse(new["worker_running"])
        self.assertFalse((Path(self.temp.name)/"outbox.sqlite").exists())

    def test_cross_account_access_is_denied_even_with_valid_signed_header(self):
        with self.assertRaises(HUB.MailHubRegistryError):
            HUB.inspect_readonly(self.path,"usr_iris","mail_alex_lanjing")
        with self.assertRaises(HUB.MailHubRegistryError):
            HUB.inspect_readonly(self.path,"usr_alex","mail_iris")
        with self.assertRaises(HUB.MailHubRegistryError):
            HUB.inspect_readonly(self.path,"usr_new","mail_iris")

    def test_suspension_or_revoked_owner_binding_fails_closed(self):
        self.conn.execute("UPDATE crm_users SET status='suspended' WHERE id='usr_new'")
        self.conn.commit()
        with self.assertRaises(HUB.MailHubRegistryError):
            HUB.inspect_readonly(self.path,"usr_new","mail_new")
        self.conn.execute("UPDATE crm_users SET status='active' WHERE id='usr_new'")
        self.conn.execute("""UPDATE user_channel_bindings SET active=0
            WHERE user_id='usr_new' AND account_id='mail_new'""")
        self.conn.commit()
        with self.assertRaises(HUB.MailHubRegistryError):
            HUB.inspect_readonly(self.path,"usr_new","mail_new")

    def test_shared_sender_owner_is_rejected_without_guessing_primary(self):
        self.conn.execute("""INSERT INTO user_channel_bindings
            (user_id,account_id,permission,is_default,active)
            VALUES('usr_new','mail_iris','owner',0,1)""")
        self.conn.commit()
        with self.assertRaises(HUB.MailHubRegistryError):
            HUB.inspect_readonly(self.path,"usr_iris","mail_iris")

    def test_signed_header_valid_only_for_exact_actor_path_and_time(self):
        headers=self.headers("mail_alex_lanjing","usr_alex")
        lower={k.lower():v for k,v in headers.items()}
        expected=("usr_alex","mail_alex_lanjing")
        self.assertEqual(HUB.verify_headers("GET",HUB.target("mail_alex_lanjing"),
                                             lower,now=TS,key=KEY),expected)
        for method,path,h,t in (
            ("POST",HUB.target("mail_alex_lanjing"),lower,TS),
            ("GET",HUB.target("mail_iris"),lower,TS),
            ("GET",HUB.target("mail_alex_lanjing"),lower,TS+31),
            ("GET",HUB.target("mail_alex_lanjing"),{**lower,"x-lanjing-hub-actor":"usr_iris"},TS),
            ("GET",HUB.target("mail_alex_lanjing"),{**lower,"x-lanjing-hub-mac":"0"*64},TS),
        ):
            with self.assertRaises(HUB.MailHubAuthError):
                HUB.verify_headers(method,path,h,now=t,key=KEY)

    def test_malformed_account_id_and_key_are_rejected(self):
        for account in ("../../etc/passwd","../mail_alex","bad@email","a"*200):
            with self.assertRaises(HUB.MailHubAuthError):
                HUB.target(account)
        with self.assertRaises(HUB.MailHubAuthError):
            HUB.signed_headers("mail_alex_lanjing","usr_alex",key=b"short")

    def test_readiness_does_not_grant_delivery_when_profile_is_ready(self):
        self.conn.execute("""UPDATE channel_accounts SET enabled=1,
            verification_status='verified' WHERE id='mail_new'""")
        self.conn.execute("""UPDATE mailbox_transport_profiles SET status='ready'
            WHERE mailbox_account_id='mail_new'""")
        self.conn.commit()
        data=HUB.inspect_readonly(self.path,"usr_new","mail_new")
        self.assertFalse(data["can_send"])
        self.assertFalse(data["can_approve"])
        self.assertFalse(data["can_schedule"])
        self.assertFalse(data["worker_running"])

    def test_actual_bridge_route_requires_signed_owner_and_no_password_leak(self):
        # Construct TestClient WITHOUT lifespan to avoid the real Iris
        # process' startup, which opens Keychain and SMTP/IMAP.
        client=TestClient(BRIDGE.app)
        self.addCleanup(client.close)
        with patch.object(HUB.RECEIPT,"keychain_key",return_value=KEY), \
             patch.object(HUB.time,"time",return_value=TS):
            target=HUB.target("mail_alex_lanjing")
            anonymous=client.get(target)
            self.assertEqual(anonymous.status_code,401)
            self.assertNotIn("alex@lanjingchemical.com",anonymous.text)
            own=client.get(target,headers=self.headers("mail_alex_lanjing","usr_alex"))
            self.assertEqual(own.status_code,200,own.text)
            data=own.json()
            self.assertEqual(data["mailbox_id"],"alex@lanjingchemical.com")
            self.assertEqual(data["compatibility_mode"],"legacy_4192_not_migrated")
            self.assertFalse(data["can_send"])
            self.assertEqual(own.headers["cache-control"],"private, no-store")
            wrong=client.get(target,headers=self.headers("mail_alex_lanjing","usr_iris"))
            self.assertEqual(wrong.status_code,401)
            iris=client.get(HUB.target("mail_iris"),
                            headers=self.headers("mail_iris","usr_iris"))
            self.assertEqual(iris.status_code,200)
            third=client.get(HUB.target("mail_new"),
                             headers=self.headers("mail_new","usr_new"))
            self.assertEqual(third.status_code,200)
            self.assertEqual(third.json()["hub_port"],4193)

    def test_keychain_not_used_in_plain_registry_checks(self):
        with patch.object(HUB.RECEIPT,"keychain_key",
                          side_effect=AssertionError("credential access forbidden")):
            HUB.inspect_readonly(self.path,"usr_alex","mail_alex_lanjing")
            HUB.inspect_readonly(self.path,"usr_iris","mail_iris")
            HUB.inspect_readonly(self.path,"usr_new","mail_new")

    def test_no_registry_read_changes_any_business_or_queue_file(self):
        before=self.conn.total_changes
        names={p.name for p in Path(self.temp.name).iterdir()}
        for uid,account in (("usr_alex","mail_alex_lanjing"),("usr_iris","mail_iris"),
                            ("usr_new","mail_new")):
            HUB.inspect_readonly(self.path,uid,account)
        self.assertEqual(before,self.conn.total_changes)
        self.assertEqual(names,{p.name for p in Path(self.temp.name).iterdir()})


if __name__=="__main__":
    unittest.main()
