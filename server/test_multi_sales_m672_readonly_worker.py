"""M6-72 real OS read-only employee processes and installation isolation.

Only fictional CRM data and temporary directories are used. launchctl and
Keychain are mocked. No SMTP, IMAP, HTTP send or live CRM business writes.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_sidecar_m672 as SIDECAR
from test_multi_sales_m658_unified_mail_hub import Unified4193MailboxTests


ROOT=Path(__file__).resolve().parents[1]
SCRIPT=ROOT/"scripts/m672_install_readonly_mail_worker.py"
spec=importlib.util.spec_from_file_location("m672_installer_test",SCRIPT)
INSTALL=importlib.util.module_from_spec(spec)
spec.loader.exec_module(INSTALL)


class EmployeeSidecarTests(unittest.TestCase):
    def setUp(self):
        fixture=Unified4193MailboxTests(
            "test_all_three_accounts_resolve_on_4193_without_touching_alex")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        self.db=fixture.path
        self.root=Path(fixture.temp.name)/"runtime"
        self.agents=Path(fixture.temp.name)/"LaunchAgents"
        self.agents.mkdir(mode=0o700)
        self.root.mkdir(mode=0o700)
        (self.root/RUNTIME.ROOT_NAME).mkdir(mode=0o700)
        self.launch_patches=[
          patch.object(INSTALL,"CRM",self.db),
          patch.object(INSTALL,"RUNTIME_ROOT",self.root),
          patch.object(INSTALL,"BASE",self.root/RUNTIME.ROOT_NAME),
          patch.object(INSTALL,"AGENTS",self.agents),
          patch.object(INSTALL,"PYTHON",Path(sys.executable)),
          patch.object(INSTALL,"_health",side_effect=lambda port:
               {"mailbox_id":"alex@lanjingchemical.com",
                "outbound_enabled":True} if port==4192 else
               {"mailbox_id":"iris@lanjingchemical.com",
                "mail_gate_version":"m671-iris-dual-release-locked-v1",
                "m671_enqueue_release_enabled":False,
                "m670_smtp_release_enabled":False,
                "outbound_enabled":False,"read_only":True}),
        ]
        for p in self.launch_patches:
            p.start()
            self.addCleanup(p.stop)
        self.procs=[]
        self.addCleanup(self._stop)

    def _stop(self):
        for process in self.procs:
            if process.poll() is None:
                process.terminate()
                try:process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill();process.wait(timeout=5)

    def spec(self,uid,aid):
        return RUNTIME.spec_for(HUB.inspect_readonly(self.db,uid,aid),self.root)

    def folder(self,uid,aid):
        s=self.spec(uid,aid)
        folder=s.control_path.parent
        folder.mkdir(mode=0o700,parents=True,exist_ok=True)
        return s

    def _start(self,uid,aid):
        s=self.folder(uid,aid)
        clean={k:v for k,v in os.environ.items() if k not in SIDECAR.BLOCKED_ENV}
        args=[sys.executable,str(ROOT/"server/multi_sales_mail_hub_sidecar_m672.py"),
              "--crm-db",str(self.db),"--runtime-root",str(self.root),
              "--owner-user-id",uid,"--account-id",aid,"--read-only"]
        p=subprocess.Popen(args,env=clean,stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE,text=True)
        self.procs.append(p)
        for _ in range(60):
            path=SIDECAR.status_path(s)
            if path.is_file():
                data=json.loads(path.read_text())
                if data.get("pid")==p.pid:
                    return p,s,data
            if p.poll() is not None:
                raise AssertionError(f"Monitor exited prematurely: {p.stderr.read()}")
            time.sleep(.1)
        raise AssertionError("Monitor did not publish private health")

    def test_two_independent_real_os_processes_private_status_no_queue(self):
        p1,s1,a=self._start("usr_iris","mail_iris")
        p2,s2,b=self._start("usr_new","mail_new")
        self.assertNotEqual(p1.pid,p2.pid)
        self.assertNotEqual(s1.slot,s2.slot)
        for spec,status in ((s1,a),(s2,b)):
            self.assertTrue(status["owner_verified"])
            self.assertFalse(status["credential_loaded"])
            self.assertFalse(status["outbound_enabled"])
            self.assertFalse(status["can_send"])
            self.assertEqual(status["smtp_actions"],0)
            self.assertFalse(spec.control_path.exists())
            self.assertFalse(spec.queue_path.exists())
        p1.terminate();p1.wait(timeout=5)
        self.assertIsNone(p2.poll())
        self.assertEqual(json.loads(SIDECAR.status_path(s1).read_text())["reason"],
                         "stopped")

    def test_suspension_and_wrong_owner_fail_closed(self):
        spec=self.folder("usr_new","mail_new")
        with self.assertRaises(HUB.MailHubRegistryError):
            SIDECAR._identity(self.db,self.root,"usr_iris","mail_new")
        self.fx.conn.execute(
            "UPDATE crm_users SET status='suspended' WHERE id='usr_new'")
        self.fx.conn.commit()
        with self.assertRaises(HUB.MailHubRegistryError):
            SIDECAR._identity(self.db,self.root,"usr_new","mail_new")
        self.assertFalse(SIDECAR.status_path(spec).exists())

    def test_inherited_smtp_secret_and_legacy_alex_denied(self):
        self.folder("usr_new","mail_new")
        with patch.dict(os.environ,{"MAIL_PASS":"not-a-real-secret"}):
            with self.assertRaises(SIDECAR.SidecarRefused):
                SIDECAR._identity(self.db,self.root,"usr_new","mail_new")
        self.folder("usr_alex","mail_alex_lanjing")
        with self.assertRaises(SIDECAR.SidecarRefused):
            SIDECAR._identity(self.db,self.root,"usr_alex","mail_alex_lanjing")

    def test_install_preflight_owner_isolated_and_no_sending(self):
        spec,report=INSTALL.preflight("usr_new","mail_new")
        self.assertFalse(report["can_send"])
        self.assertFalse(report["credential_loaded"])
        self.assertFalse(report["queue_created"])
        self.assertFalse(report["installed"])
        self.assertEqual(report["slot"],spec.slot)
        with self.assertRaises(INSTALL.InstallationRefused):
            INSTALL.preflight("usr_iris","mail_new")
        with self.assertRaises(INSTALL.InstallationRefused):
            INSTALL.preflight("usr_alex","mail_alex_lanjing")

    def test_install_preserves_private_agent_unique_label_no_keychain(self):
        s=self.spec("usr_new","mail_new")
        cmds=[]
        def launch(*args):cmds.append(args)
        with (patch.object(INSTALL,"_launchctl",side_effect=launch),
              patch.object(INSTALL,"_pid",return_value=123),
              patch.object(INSTALL,"_status",return_value={"ok":True})):
            result=INSTALL.install("usr_new","mail_new")
        self.assertEqual(len(cmds),1)
        self.assertEqual(cmds[0][0],"bootstrap")
        self.assertTrue(INSTALL.path(s).is_file())
        self.assertTrue(result["read_only_monitor_attested"])
        self.assertFalse(s.queue_path.exists())
        self.assertFalse(s.control_path.exists())
        self.assertNotIn("4192",INSTALL.label(s))
        self.assertNotIn("MAIL_PASS",str(INSTALL.definition(s)))

    def test_existing_agent_different_account_identity_must_fail(self):
        s=self.spec("usr_new","mail_new")
        path=INSTALL.path(s)
        path.write_text("not a plist",encoding="utf-8")
        with self.assertRaises(INSTALL.InstallationRefused):
            INSTALL.preflight("usr_new","mail_new")

    def test_failed_startup_rolls_back_only_own_agent(self):
        s=self.spec("usr_new","mail_new")
        calls=[]
        ticks=iter((100.0,121.0))
        with (patch.object(INSTALL,"_launchctl",
                           side_effect=lambda *a:calls.append(a)),
              patch.object(INSTALL,"_pid",return_value=None),
              patch.object(INSTALL.time,"monotonic",side_effect=lambda:next(ticks))):
            with self.assertRaises(INSTALL.InstallationRefused):
                INSTALL.install("usr_new","mail_new")
        self.assertEqual([x[0] for x in calls],["bootstrap","bootout"])
        self.assertFalse(INSTALL.path(s).exists())
        self.assertFalse(s.queue_path.exists())

    def test_queue_exists_refuses_monitor_to_avoid_counterfeit_active_worker(self):
        s=self.folder("usr_new","mail_new")
        s.queue_path.write_bytes(b"non-queue")
        with self.assertRaises(INSTALL.InstallationRefused):
            INSTALL.preflight("usr_new","mail_new")
        with self.assertRaises(SIDECAR.SidecarRefused):
            SIDECAR._identity(self.db,self.root,"usr_new","mail_new")


if __name__=="__main__":
    unittest.main()
