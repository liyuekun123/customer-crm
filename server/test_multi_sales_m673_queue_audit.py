"""M6-73 read-only queue inspection; test DBs and fake employees only."""
from __future__ import annotations

import os
import sqlite3
import time
import unittest
from unittest.mock import patch

import multi_sales_mail_hub_queue_audit_m673 as AUDIT
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_sidecar_m672 as SIDECAR
from test_multi_sales_m672_readonly_worker import EmployeeSidecarTests


IDENTITY="""CREATE TABLE m673_queue_identity(
 slot TEXT PRIMARY KEY, account_id TEXT, owner_user_id TEXT,
 sender TEXT, dispatch_enabled INTEGER, schema_version INTEGER)"""
JOBS="""CREATE TABLE m673_held_jobs(
 slot TEXT, job_id TEXT, state TEXT)"""


class DisabledQueueReadOnlyTests(unittest.TestCase):
    def setUp(self):
        fixture=EmployeeSidecarTests(
            "test_two_independent_real_os_processes_private_status_no_queue")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        self.spec=self.fx.folder("usr_new","mail_new")

    def initialize(self,*,slot=None,release=0,job=False,control=True):
        spec=self.spec
        if control:
            with patch.dict(os.environ,{"CRM_TEST_MODE":"1"}):
                self.assertEqual(
                    RUNTIME.provision_for_synthetic_test(
                        spec,test_mode=True),"provisioned_inactive")
        with sqlite3.connect(spec.queue_path) as q:
            q.execute(IDENTITY)
            q.execute(JOBS)
            q.execute("INSERT INTO m673_queue_identity VALUES(?,?,?,?,?,?)",
                      (slot or spec.slot,spec.account_id,
                       spec.owner_user_id,spec.sender,release,1))
            if job:
                q.execute("INSERT INTO m673_held_jobs VALUES(?,?,?)",
                          (spec.slot,"FAKE-JOB","held"))
            q.commit()
        os.chmod(spec.queue_path,0o600)

    def test_missing_queue_is_safe_but_never_sendable(self):
        status=AUDIT.inspect(self.spec)
        self.assertEqual(status["state"],"absent")
        self.assertFalse(status["can_send"])

    def test_private_disabled_empty_queue_can_be_inspected(self):
        self.initialize()
        result=AUDIT.inspect(self.spec)
        self.assertEqual(result["state"],"disabled_empty")
        self.assertEqual(result["job_count"],0)
        self.assertFalse(result["can_send"])
        self.assertEqual(SIDECAR._identity(
            self.fx.db,self.fx.root,"usr_new","mail_new"),self.spec)
        health=SIDECAR.publish(self.spec,healthy=True)
        self.assertTrue(health["queue_present"])
        self.assertEqual(health["queue_state"],"disabled_empty")
        self.assertFalse(health["outbound_enabled"])

    def test_real_process_observes_existing_disabled_queue(self):
        self.initialize()
        process,spec,status=self.fx._start("usr_new","mail_new")
        self.assertIsNone(process.poll())
        self.assertTrue(status["queue_present"])
        self.assertEqual(status["queue_state"],"disabled_empty")
        self.assertFalse(status["credential_loaded"])
        self.assertFalse(status["can_send"])
        self.assertEqual(status["smtp_actions"],0)

    def test_running_process_survives_safe_queue_appearing(self):
        process,spec,_=self.fx._start("usr_new","mail_new")
        self.assertIsNone(process.poll())
        self.initialize()
        last=None
        for _ in range(125):
            last=SIDECAR.status_path(spec).read_text()
            import json
            status=json.loads(last)
            if status.get("queue_state")=="disabled_empty":
                break
            time.sleep(.1)
        self.assertIsNone(process.poll())
        self.assertEqual(status["queue_state"],"disabled_empty")
        self.assertTrue(status["queue_present"])
        self.assertFalse(status["can_send"])

    def test_corrupt_queue_causes_running_process_to_stop(self):
        process,spec,_=self.fx._start("usr_new","mail_new")
        self.initialize()
        for _ in range(125):
            import json
            status=json.loads(SIDECAR.status_path(spec).read_text())
            if status.get("queue_state")=="disabled_empty":
                break
            time.sleep(.1)
        self.assertEqual(status["queue_state"],"disabled_empty")
        spec.queue_path.write_bytes(b"corrupt")
        self.assertEqual(process.wait(timeout=16),2)
        with self.assertRaises(SIDECAR.SidecarRefused):
            SIDECAR._identity(self.fx.db,self.fx.root,"usr_new","mail_new")

    def test_cross_owner_queue_is_rejected(self):
        self.initialize(slot="f"*64)
        with self.assertRaises(AUDIT.QueueAuditError):
            AUDIT.inspect(self.spec)
        with self.assertRaises(SIDECAR.SidecarRefused):
            SIDECAR._identity(self.fx.db,self.fx.root,"usr_new","mail_new")

    def test_release_flag_must_remain_zero(self):
        self.initialize(release=1)
        with self.assertRaises(AUDIT.QueueAuditError):
            AUDIT.inspect(self.spec)

    def test_unreconciled_jobs_are_not_silently_dropped(self):
        self.initialize(job=True)
        with self.assertRaises(AUDIT.QueueAuditError):
            AUDIT.inspect(self.spec)

    def test_queue_without_control_is_rejected(self):
        self.initialize(control=False)
        with self.assertRaises(AUDIT.QueueAuditError):
            AUDIT.inspect(self.spec)

    def test_corrupt_queue_is_rejected(self):
        self.initialize()
        self.spec.queue_path.write_bytes(b"corrupt")
        with self.assertRaises(AUDIT.QueueAuditError):
            AUDIT.inspect(self.spec)

    def test_nonprivate_file_is_rejected(self):
        self.initialize()
        os.chmod(self.spec.queue_path,0o644)
        with self.assertRaises(AUDIT.QueueAuditError):
            AUDIT.inspect(self.spec)

    def test_symlinked_queue_is_rejected(self):
        self.initialize()
        old=self.spec.queue_path
        moved=old.with_suffix(".storage")
        old.rename(moved)
        old.symlink_to(moved)
        with self.assertRaises(AUDIT.QueueAuditError):
            AUDIT.inspect(self.spec)


if __name__=="__main__":
    unittest.main()
