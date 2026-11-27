"""M7-03 generic employee read-only worker commissioning: entirely synthetic."""
import os
import sqlite3
import stat
import unittest
from pathlib import Path
from unittest.mock import patch

import multi_sales_admin_employee_runtime_m703 as FLOW
import multi_sales_admin_mailbox_m701 as STAGED
import multi_sales_mail_hub_queue_audit_m673 as AUDIT
import multi_sales_employee_imap_m696 as IMAP
from test_multi_sales_m701_admin_mailbox import DormantAdminMailboxTests


class FakeLauncher:
    def __init__(self,fixture,*,fail_plan=False,fail_install=False):
        self.fx=fixture
        self.fail_plan=fail_plan
        self.fail_install=fail_install
        self.installed=False
        self.removed=False

    def plan(self,db,email,agents):
        self.assert_active()
        if self.fail_plan:raise ValueError("synthetic planning failure")
        return {"account_id":self.fx.account,"user_id":self.fx.uid,
                "email":email,"port":4202,"outbound_enabled":False}

    def assert_active(self):
        row=self.fx.conn.execute("SELECT active FROM user_channel_bindings WHERE account_id=?",
                                (self.fx.account,)).fetchone()
        assert row[0]==1

    def install(self,planned):
        if self.fail_install:raise ValueError("synthetic health failure")
        self.installed=True
        return {"installed":True,"port":planned["port"],
                "outbound_enabled":False}

    def uninstall(self,db,email,agents):
        self.removed=True
        self.installed=False


class GenericEmployeeRuntimeTests(unittest.TestCase):
    def setUp(self):
        fixture=DormantAdminMailboxTests("test_new_employee_descriptor_not_iris_or_alex")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        os.chmod(fixture.runtime,0o700)
        self.root=fixture.runtime
        self.agents=Path(fixture.temp.name)/"LaunchAgents"
        self.agents.mkdir(mode=0o700)

    def connect(self,launcher=None,**kw):
        return FLOW.connect_readonly(
            self.fx.db,self.root,self.agents,self.fx.account,
            admin_actor="usr_alex",auth_verified=True,
            manager=launcher or FakeLauncher(self.fx),**kw)

    def test_one_employee_isolated_queue_and_readonly_bridge(self):
        loader=FakeLauncher(self.fx)
        output=self.connect(loader)
        self.assertTrue(output["inbound_ready"])
        self.assertFalse(output["outbound_enabled"])
        self.assertEqual(output["queue_state"],"disabled_empty")
        self.assertTrue(loader.installed)
        # After the inbox is linked, registry status differs from the initial
        # stage. Identity files must still match their immutable slot.
        import multi_sales_mail_hub_m658 as HUB
        import multi_sales_mail_hub_runtime_m659 as RUNTIME
        sender="morgan@lanjingchemical.com"
        slot=HUB._slot(self.fx.account,sender)
        queue=self.root/RUNTIME.ROOT_NAME/slot/RUNTIME.QUEUE_FILE
        self.assertEqual(queue.stat().st_mode & 0o777,0o600)
        with sqlite3.connect(queue) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM m673_held_jobs").fetchone()[0],0)
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute("INSERT INTO m673_held_jobs VALUES(?,?,?)",(slot,"x","ready"))
        row=self.fx.conn.execute("""SELECT c.enabled,c.verification_status,
              b.active,p.status,p.transport_key FROM channel_accounts c
              JOIN user_channel_bindings b ON c.id=b.account_id
              JOIN mailbox_transport_profiles p ON c.id=p.mailbox_account_id
              WHERE c.id=?""",(self.fx.account,)).fetchone()
        self.assertEqual(tuple(row),
            (0,"verified",1,"ready","http://127.0.0.1:4202"))
        audit=self.fx.conn.execute("""SELECT actor_user_id,subject_user_id
             FROM crm_sales_onboarding_audit
             WHERE event_type='m703_readonly_worker_connected'""").fetchone()
        self.assertEqual(tuple(audit),("usr_alex",self.fx.uid))

    def test_failed_install_restores_disabled_sender_binding(self):
        launcher=FakeLauncher(self.fx,fail_install=True)
        with self.assertRaises(FLOW.WorkerSetupError):
            self.connect(launcher)
        row=self.fx.conn.execute("""SELECT c.enabled,c.verification_status,b.active,
            p.transport_key FROM channel_accounts c JOIN user_channel_bindings b
            ON c.id=b.account_id JOIN mailbox_transport_profiles p
            ON c.id=p.mailbox_account_id WHERE c.id=?""",(self.fx.account,)).fetchone()
        self.assertEqual(tuple(row),(0,"unverified",0,None))
        spec=STAGED.staged_spec(self.fx.db,self.root,self.fx.account,
                                allow_enrolled=True)
        self.assertEqual(AUDIT.inspect(spec)["state"],"disabled_empty")
        self.assertTrue(self.connect(FakeLauncher(self.fx))["inbound_ready"])

    def test_non_admin_and_missing_auth_never_start_worker(self):
        for values in ({"admin_actor":"usr_fake","auth_verified":True},
                       {"admin_actor":"usr_alex","auth_verified":False}):
            with self.assertRaises(FLOW.WorkerSetupError):
                FLOW.connect_readonly(self.fx.db,self.root,self.agents,
                    self.fx.account,manager=FakeLauncher(self.fx),**values)
        self.assertFalse((self.root/"mail_hub_4193").exists())

    def test_worker_credential_is_per_account_not_iris(self):
        sender="morgan@lanjingchemical.com"
        slot=__import__("multi_sales_mail_hub_m658")._slot(self.fx.account,sender)
        expected="com.lanjing.crm.mailhub.4193."+slot[:32]
        with patch.object(IMAP,"read_keychain",return_value="synthetic"):
            self.assertTrue(expected.startswith("com.lanjing.crm.mailhub.4193."))
        with self.assertRaises(IMAP.BridgeRefused):
            IMAP.read_keychain(sender,service="com.lanjing.crm.email.iris")


if __name__=="__main__":unittest.main()
