"""Synthetic signed health, owner ambiguity, shared failures, tick isolation."""
import os
import unittest
from unittest.mock import patch
from contextlib import closing

import mailbox_health_scope as S
import multi_sales_inbound_worker as WORK
import multi_sales_mailbox as MAIL
import test_multi_sales_m716_signed_inbound_health as BASE
import test_lanjing_native_employee_inbox as INBOX


class ScopeTests(unittest.TestCase):
    def setUp(self):
        f=BASE.SignedInboxHealthTests("test_both_signed_streams_and_legacy_cursor_are_consistent")
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f=f
        self.c=f.conn
        self.c.execute("UPDATE mailbox_transport_profiles SET transport_key='http://127.0.0.1:4193' WHERE mailbox_account_id='mail_c'")
        self.hub=dict(ok=True,runtime_policy_current=True,
            scheduler_paused_for_policy_reload=False,signed_control_ready=True,
            account_isolated=True,service="lanjing-unified-email-hub")

    def plan(self,**kw):
        options=dict(accounts={"Alex":"mail_b","Iris":"mail_c"},
            commissioned={"mail_b","mail_c"},hub_health=self.hub,
            key_file=self.f.pin,activation_marker=self.f.marker,
            alex_account_id="mail_b",now=self.f.now)
        options.update(kw)
        return S.plan(self.c,**options)

    def test_both_ready_and_each_single_stream_failure(self):
        self.assertEqual(self.plan()["eligible"],{"mail_b":"usr_b","mail_c":"usr_c"})
        for bad,good,owner in (("mail_b","mail_c","usr_c"),("mail_c","mail_b","usr_b")):
            for stream in ("replies","bounces"):
                self.c.execute("UPDATE email_account_sync_leases SET last_error='synthetic' WHERE account_id=? AND stream=?",(bad,stream))
                r=self.plan()
                self.assertTrue(r["global_ready"],r)
                self.assertEqual(r["eligible"],{good:owner})
                self.assertEqual(r["blocked"],{bad:"signed_inbound_not_healthy"})
                self.c.execute("UPDATE email_account_sync_leases SET last_error=NULL WHERE account_id=? AND stream=?",(bad,stream))

    def test_shared_health_blocks_all(self):
        for flag,value in (("ok",False),("runtime_policy_current",False),
            ("signed_control_ready",False),("account_isolated",False),
            ("scheduler_paused_for_policy_reload",True)):
            self.assertEqual(self.plan(hub_health={**self.hub,flag:value})["eligible"],{})
        self.assertFalse(self.plan(commissioned={"mail_c"})["global_ready"])
        import json
        policy=json.loads(self.f.pin.read_text())
        policy["required_accounts"].remove("mail_b")
        self.f.pin.write_text(json.dumps(policy))
        self.assertFalse(self.plan()["global_ready"])
        self.f.pin.unlink()
        self.assertFalse(self.plan()["global_ready"])

    def test_disabled_and_ambiguous_owner(self):
        self.c.execute("UPDATE channel_accounts SET enabled=0 WHERE id='mail_b'")
        self.assertEqual(self.plan()["eligible"],{"mail_c":"usr_c"})
        self.c.execute("UPDATE channel_accounts SET enabled=1 WHERE id='mail_b'")
        self.c.execute("INSERT INTO user_channel_bindings(user_id,account_id,is_default) VALUES('usr_c','mail_b',0)")
        self.assertNotIn("mail_b",self.plan()["eligible"])

    def test_fresh_recheck_rejects_revoke(self):
        self.assertIn("mail_b",self.plan()["eligible"])
        self.c.execute("UPDATE user_channel_bindings SET active=0 WHERE account_id='mail_b'")
        self.assertNotIn("mail_b",self.plan()["eligible"])

    def test_real_sender_guard_revalidates_health_identity_and_transfer(self):
        import time
        import crm_runtime_control as CONTROL
        import release_drain as DRAIN
        self.c.execute("UPDATE crm_users SET username='c@lanjingchemical.com' WHERE id='usr_c'")
        self.c.execute("INSERT INTO email_account_signatures(account_id,signature_text,signature_html) VALUES('mail_c','Fixture','<p>Fixture</p>')")
        self.c.execute("UPDATE email_account_sync_leases SET last_error='fixture' WHERE account_id='mail_b'")
        options=dict(accounts={"Alex":"mail_b","Iris":"mail_c"},commissioned={"mail_b","mail_c"},
            key_file=self.f.pin,activation_marker=self.f.marker,alex_account_id="mail_b",now=self.f.now)
        env={"CRM_ACTIVE_COMPANY":"LANJING","CRM_MULTI_USER_AUTH":"0",
            "CRM_NATIVE_EMPLOYEE_ROUTING":"1","CRM_4192_RETIRED":"1",
            "CRM_MULTI_INBOUND_APPLY_ENABLED":"1","CRM_MULTI_INBOUND_WORKER_ENABLED":"1",
            "CRM_MULTI_INBOUND_ACCOUNT_IDS":"mail_b,mail_c","CRM_MULTI_INBOUND_STREAMS":"replies,bounces",
            "LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED":"1",
            "LANJING_4193_STEP4_INBOUND_TRANSPORT_ENABLED":"1","EMAIL_MCP_HTTP_URL":S.HUB_ENDPOINT}
        with patch.dict(os.environ,env),patch.object(CONTROL,"automation_enabled",return_value=True),patch.object(DRAIN,"holding",return_value=False):
            scope=S.ScopedDraft(owner="usr_c",account="mail_c",options=options,probe=lambda:self.hub)
            self.assertEqual(scope.require(self.c,"C-c",scope.observe())["mailbox_account_id"],"mail_c")
            with self.assertRaises(S.ScopeRevoked):scope.require(self.c,"C-b",scope.observe())
            with self.assertRaises(S.ScopeRevoked):scope.require(self.c,"C-c",(time.monotonic()-11,self.hub))
            self.c.execute("UPDATE email_account_sync_leases SET last_error='fixture' WHERE account_id='mail_c' AND stream='bounces'")
            with self.assertRaises(S.ScopeRevoked):scope.require(self.c,"C-c",scope.observe())
            self.c.execute("UPDATE email_account_sync_leases SET last_error=NULL WHERE account_id='mail_c'")
            self.assertEqual(scope.require(self.c,"C-c",scope.observe())["user_id"],"usr_c")
            self.c.execute("UPDATE customers SET owner_user_id='usr_b' WHERE id='C-c'")
            with self.assertRaises(S.ScopeRevoked):scope.require(self.c,"C-c",scope.observe())


class InboundIsolationTests(unittest.TestCase):
    def setUp(self):
        f=INBOX.NativeAccountIngestTests("test_native_only_commissioned_account_is_polled")
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f=f

    def test_identity_exception_does_not_starve_other_account(self):
        calls=[]
        def poll(**kw):
            calls.append((kw["account_id"],kw["stream"]))
            if kw["account_id"]=="mail_b":
                raise MAIL.MailboxIdentityError("synthetic revoked identity")
            return {"ok":True,"account_id":kw["account_id"],"stream":kw["stream"]}
        with patch.dict(os.environ,{"CRM_MULTI_INBOUND_ACCOUNT_IDS":"mail_b,mail_c",
                "CRM_MULTI_INBOUND_STREAMS":"replies,bounces"}),patch.object(WORK,"run_one",side_effect=poll):
            results=WORK.tick(conn_factory=self.f.conn)
        self.assertEqual(calls,[("mail_b","replies"),("mail_c","replies"),("mail_c","bounces")])
        self.assertFalse(results[0]["ok"])
        self.assertTrue(all(r["ok"] for r in results[1:]))
        with closing(self.f.conn()) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM email_account_sync_cursors").fetchone()[0],0)

    def test_shared_database_error_does_not_get_swallowed(self):
        import sqlite3
        with patch.dict(os.environ,{"CRM_MULTI_INBOUND_ACCOUNT_IDS":"mail_b,mail_c"}),patch.object(
                WORK,"run_one",side_effect=sqlite3.OperationalError("synthetic shared failure")) as fn:
            with self.assertRaises(sqlite3.OperationalError):
                WORK.tick(conn_factory=self.f.conn)
            self.assertEqual(fn.call_count,1)
