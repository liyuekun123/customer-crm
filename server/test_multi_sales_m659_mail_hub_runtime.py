"""M6-59 isolated 4193 mailbox execution/storage foundation, synthetic only.

All credentials fake, CRM database temporary. No real queue migration, SMTP,
IMAP, scheduler, Keychain passwords, launchd mutation or Alex 4192 touching.
"""
from __future__ import annotations

import os
import gc
import sqlite3
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

import iris_email_bridge as BRIDGE
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
from test_multi_sales_m658_unified_mail_hub import Unified4193MailboxTests,KEY,TS


class MailHubRuntimeIsolationTests(unittest.TestCase):
    def setUp(self):
        base=Unified4193MailboxTests("test_all_three_accounts_resolve_on_4193_without_touching_alex")
        base.setUp()
        self.addCleanup(base.doCleanups)
        self.base=base
        self.conn=base.conn
        self.db=base.path
        self.runtime=Path(base.temp.name)/"runtime"
        self.alex="mail_alex_lanjing"
        self.iris="mail_iris"
        self.third="mail_new"

    def inspect(self,uid,account):
        return RUNTIME.inspect_runtime(self.db,uid,account,self.runtime,
                              iris_source_running=(account==self.iris))

    def test_repeated_owner_and_control_reads_close_sqlite_fds_without_gc(self):
        # Reproduces the real 4193 scheduler leak: sqlite's context manager
        # commits but does not close; garbage collection must not be needed
        # to release the two DB+WAL handles each scheduler iteration.
        if not Path('/dev/fd').exists():self.skipTest('No FD inventory')
        spec=self.spec('usr_iris',self.iris)
        with patch.dict(os.environ,{'CRM_TEST_MODE':'1'}):
            RUNTIME.provision_for_synthetic_test(spec,test_mode=True)
        gc_was_enabled=gc.isenabled()
        gc.disable()
        try:
            before=len(os.listdir('/dev/fd'))
            for _ in range(110):
                x=self.inspect('usr_iris',self.iris)
                self.assertEqual(x['runtime_state'],'provisioned_inactive')
            after=len(os.listdir('/dev/fd'))
        finally:
            if gc_was_enabled:gc.enable()
        self.assertLessEqual(after-before,5,(before,after))

    def spec(self,uid,account):
        row=HUB.inspect_readonly(self.db,uid,account)
        return RUNTIME.spec_for(row,self.runtime)

    def test_three_isolated_runtime_slots_and_nonoverlapping_keychain_descriptors(self):
        values=[self.spec(uid,account) for uid,account in (
            ("usr_alex",self.alex),("usr_iris",self.iris),("usr_new",self.third))]
        self.assertEqual(len({v.slot for v in values}),3)
        self.assertEqual(len({v.control_path for v in values}),3)
        self.assertEqual(len({v.queue_path for v in values}),3)
        self.assertEqual(len({v.keychain_service for v in values}),3)
        self.assertEqual([v.keychain_account for v in values],[
            "alex@lanjingchemical.com","iris@lanjingchemical.com",
            "new.employee@example.test"])
        self.assertNotIn("iris_email_outbox.db",[v.queue_path.name for v in values])
        self.assertNotIn("luoke-email-mcp",[str(v.queue_path) for v in values])
        self.assertTrue(all(not v.queue_path.exists() for v in values))
        self.assertTrue(all(not v.control_path.exists() for v in values))

    def test_live_style_inspections_make_no_files_and_have_no_send_authority(self):
        before=self.conn.total_changes
        for uid,account in (("usr_alex",self.alex),("usr_iris",self.iris),
                            ("usr_new",self.third)):
            result=self.inspect(uid,account)
            self.assertEqual(result["runtime_state"],"unprovisioned")
            self.assertEqual(result["hub_port"],4193)
            self.assertFalse(result["worker_process_running"])
            self.assertFalse(result["credential_loaded"])
            self.assertFalse(result["queue_dispatch_enabled"])
            self.assertFalse(result["can_send"])
            self.assertTrue(result["read_only"])
        self.assertFalse(self.runtime.exists())
        self.assertEqual(self.conn.total_changes,before)

    def test_provisioning_requires_explicit_synthetic_test_mode(self):
        item=self.spec("usr_iris",self.iris)
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(RUNTIME.RuntimeIsolationError):
                RUNTIME.provision_for_synthetic_test(item,test_mode=True)
        with patch.dict(os.environ,{"CRM_TEST_MODE":"1"}):
            with self.assertRaises(RUNTIME.RuntimeIsolationError):
                RUNTIME.provision_for_synthetic_test(item,test_mode=False)
        self.assertFalse(self.runtime.exists())

    def test_even_test_mode_cannot_provision_real_runtime_directory(self):
        item=self.spec("usr_new",self.third)
        misplaced=replace(item,control_path=Path(
            "/Users/liyuekun/chem_research/customer-crm/runtime/mail_hub_4193/"
            "not_synthetic/control.sqlite3"))
        with patch.dict(os.environ,{"CRM_TEST_MODE":"1"}):
            with self.assertRaises(RUNTIME.RuntimeIsolationError):
                RUNTIME.provision_for_synthetic_test(misplaced,test_mode=True)

    def test_idempotent_account_control_survives_restart_without_creating_jobs(self):
        item=self.spec("usr_new",self.third)
        with patch.dict(os.environ,{"CRM_TEST_MODE":"1"}):
            first=RUNTIME.provision_for_synthetic_test(item,test_mode=True)
            second=RUNTIME.provision_for_synthetic_test(item,test_mode=True)
        self.assertEqual(first,"provisioned_inactive")
        self.assertEqual(second,"provisioned_inactive")
        self.assertEqual(self.inspect("usr_new",self.third)["runtime_state"],
                         "provisioned_inactive")
        self.assertFalse(item.queue_path.exists())
        self.assertEqual(stat.S_IMODE(item.control_path.stat().st_mode),0o600)
        self.assertEqual(stat.S_IMODE(item.control_path.parent.stat().st_mode),0o700)
        self.assertEqual(self.inspect("usr_alex",self.alex)["runtime_state"],
                         "unprovisioned")
        self.assertEqual(self.inspect("usr_iris",self.iris)["runtime_state"],
                         "unprovisioned")

    def test_cross_sender_or_owner_control_file_conflicts(self):
        item=self.spec("usr_new",self.third)
        with patch.dict(os.environ,{"CRM_TEST_MODE":"1"}):
            RUNTIME.provision_for_synthetic_test(item,test_mode=True)
            wrong_owner=replace(item,owner_user_id="usr_iris")
            with self.assertRaises(RUNTIME.RuntimeIsolationError):
                RUNTIME.provision_for_synthetic_test(wrong_owner,test_mode=True)
        self.assertEqual(RUNTIME._read_control(wrong_owner),"identity_conflict")
        self.assertEqual(RUNTIME._read_control(item),"provisioned_inactive")

    def test_unsafe_symlink_never_followed_for_read_or_write(self):
        item=self.spec("usr_new",self.third)
        other=Path(self.base.temp.name)/"external"
        other.mkdir()
        folder=item.control_path.parent
        folder.parent.mkdir(parents=True,exist_ok=True)
        folder.symlink_to(other,target_is_directory=True)
        self.assertEqual(RUNTIME._read_control(item),"unsafe_path")
        with patch.dict(os.environ,{"CRM_TEST_MODE":"1"}):
            with self.assertRaises(RUNTIME.RuntimeIsolationError):
                RUNTIME.provision_for_synthetic_test(item,test_mode=True)
        self.assertEqual(list(other.iterdir()),[])

    def test_concurrent_requests_for_same_account_cannot_duplicate_identity(self):
        item=self.spec("usr_new",self.third)
        with patch.dict(os.environ,{"CRM_TEST_MODE":"1"}):
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures=[pool.submit(RUNTIME.provision_for_synthetic_test,item,
                         test_mode=True) for _ in range(4)]
                outcomes=[f.result(timeout=20) for f in futures]
        self.assertEqual(outcomes,["provisioned_inactive"]*4)
        with sqlite3.connect(item.control_path) as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM account_runtime").fetchone()[0],1)
        self.assertFalse(item.queue_path.exists())

    def test_revoked_account_cannot_read_previously_created_runtime(self):
        item=self.spec("usr_new",self.third)
        with patch.dict(os.environ,{"CRM_TEST_MODE":"1"}):
            RUNTIME.provision_for_synthetic_test(item,test_mode=True)
        self.conn.execute("UPDATE crm_users SET status='suspended' WHERE id='usr_new'")
        self.conn.commit()
        with self.assertRaises(HUB.MailHubRegistryError):
            self.inspect("usr_new",self.third)
        self.assertEqual(self.inspect("usr_iris",self.iris)["runtime_state"],
                         "unprovisioned")

    def test_mailhub_readiness_does_not_load_keychain_or_start_smtp(self):
        with patch.object(HUB.RECEIPT,"keychain_key",
                          side_effect=AssertionError("unexpected credential load")):
            self.inspect("usr_alex",self.alex)
            self.inspect("usr_iris",self.iris)
            self.inspect("usr_new",self.third)
        for bad in (None,object(),{"approved":True,"expected_sender":
                                      "iris@lanjingchemical.com"}):
            with self.assertRaises(RUNTIME.RuntimeIsolationError):
                RUNTIME.forbid_outbound(bad)

    def test_hmac_domain_separate_from_old_4193_status_and_path_bound(self):
        auth=RUNTIME.signed_headers(self.alex,"usr_alex",timestamp=TS,key=KEY)
        low={k.lower():v for k,v in auth.items()}
        self.assertEqual(
            RUNTIME.verify_headers("GET",RUNTIME.target(self.alex),low,
                                   now=TS,key=KEY),("usr_alex",self.alex))
        old=HUB.signed_headers(self.alex,"usr_alex",timestamp=TS,key=KEY)
        with self.assertRaises(HUB.MailHubAuthError):
            RUNTIME.verify_headers("GET",RUNTIME.target(self.alex),
                {k.lower():v for k,v in old.items()},now=TS,key=KEY)
        for method,path,actor,t in (
            ("POST",RUNTIME.target(self.alex),"usr_alex",TS),
            ("GET",RUNTIME.target(self.third),"usr_alex",TS),
            ("GET",RUNTIME.target(self.alex),"usr_iris",TS),
            ("GET",RUNTIME.target(self.alex),"usr_alex",TS+31),
        ):
            forged={**low,"x-lanjing-runtime-actor":actor}
            with self.assertRaises(HUB.MailHubAuthError):
                RUNTIME.verify_headers(method,path,forged,now=t,key=KEY)

    def test_actual_4193_route_requires_owner_and_does_not_create_queue(self):
        # Redirect the route's runtime-root into the fictional temp folder:
        # no production runtime filesystem inspection during tests.
        with patch.object(BRIDGE,"BASE",Path(self.base.temp.name)):
            self._exercise_fake_4193_route()
        self.assertFalse(self.runtime.exists())

    def _exercise_fake_4193_route(self):
        client=TestClient(BRIDGE.app) # Never start real Iris lifespan.
        self.addCleanup(client.close)
        with patch.object(HUB.RECEIPT,"keychain_key",return_value=KEY),\
             patch.object(HUB.time,"time",return_value=TS):
            for uid,account in (("usr_alex",self.alex),
                                ("usr_iris",self.iris),
                                ("usr_new",self.third)):
                path=RUNTIME.target(account)
                noauth=client.get(path)
                self.assertEqual(noauth.status_code,401)
                self.assertNotIn("mailbox_id",noauth.text)
                auth=client.get(path,headers=RUNTIME.signed_headers(
                    account,uid,timestamp=TS,key=KEY))
                self.assertEqual(auth.status_code,200,auth.text)
                self.assertEqual(auth.json()["account_id"],account)
                self.assertFalse(auth.json()["can_send"])
                self.assertEqual(auth.json()["runtime_state"],"unprovisioned")
                self.assertEqual(auth.headers["cache-control"],"private, no-store")
            cross=client.get(RUNTIME.target(self.alex),
                     headers=RUNTIME.signed_headers(
                         self.alex,"usr_iris",timestamp=TS,key=KEY))
            self.assertEqual(cross.status_code,401)


if __name__=="__main__":
    unittest.main()
