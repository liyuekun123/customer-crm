"""M6-73 empty-only employee queue enrollment. Fictional accounts/temp DB."""
from __future__ import annotations

import os
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

import multi_sales_mail_hub_queue_audit_m673 as AUDIT
import multi_sales_mail_hub_queue_init_m673 as INIT
import multi_sales_mail_hub_sidecar_m672 as SIDECAR
from test_multi_sales_m672_readonly_worker import EmployeeSidecarTests


class DormantStorageTests(unittest.TestCase):
    def setUp(self):
        fixture=EmployeeSidecarTests(
            "test_two_independent_real_os_processes_private_status_no_queue")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        self.spec=self.fx.folder("usr_new","mail_new")

    def enroll(self,owner="usr_new",account="mail_new"):
        return INIT.enroll_disabled(self.fx.db,self.fx.root,owner,account)

    def test_one_account_empty_privileged_files_but_never_send(self):
        result=self.enroll()
        self.assertTrue(result["created"])
        self.assertFalse(result["can_send"])
        self.assertEqual(AUDIT.inspect(self.spec)["state"],"disabled_empty")
        for path in (self.spec.control_path,self.spec.queue_path):
            self.assertEqual(path.stat().st_mode&0o777,0o600)
        with sqlite3.connect(self.spec.queue_path) as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM m673_held_jobs").fetchone()[0],0)
            with self.assertRaises(sqlite3.Error):
                conn.execute("""INSERT INTO m673_held_jobs
                       VALUES(?,?,?)""",(self.spec.slot,"TEST","held"))
        with self.assertRaises(INIT.QueueEnrollmentError):
            INIT.forbid_send()

    def test_repeated_enrollment_idempotent_preserves_identity(self):
        self.assertTrue(self.enroll()["created"])
        repeat=self.enroll()
        self.assertFalse(repeat["created"])
        self.assertFalse(repeat["can_send"])

    def test_other_employee_cannot_take_over_existing_queue(self):
        self.enroll()
        with self.assertRaises(INIT.QueueEnrollmentError):
            self.enroll("usr_iris","mail_new")
        self.assertEqual(AUDIT.inspect(self.spec)["state"],"disabled_empty")

    def test_legacy_alex_denied_before_writing_runtime_files(self):
        legacy=self.fx.folder("usr_alex","mail_alex_lanjing")
        with self.assertRaises(INIT.QueueEnrollmentError):
            self.enroll("usr_alex","mail_alex_lanjing")
        self.assertFalse(legacy.control_path.exists())
        self.assertFalse(legacy.queue_path.exists())

    def test_existing_one_sided_control_refused_without_repair(self):
        with sqlite3.connect(self.spec.control_path) as conn:
            conn.execute("CREATE TABLE fake(x)")
        os.chmod(self.spec.control_path,0o600)
        with self.assertRaises(INIT.QueueEnrollmentError):
            self.enroll()
        self.assertFalse(self.spec.queue_path.exists())

    def test_do_not_enroll_from_inherited_mail_secret(self):
        with patch.dict(os.environ,{"MAIL_PASS":"fictional-do-not-read"}):
            with self.assertRaises(INIT.QueueEnrollmentError):
                self.enroll()
        self.assertFalse(self.spec.queue_path.exists())

    def test_disabled_queue_accepted_by_real_sidecar_process(self):
        self.enroll()
        proc,spec,status=self.fx._start("usr_new","mail_new")
        self.assertIsNone(proc.poll())
        self.assertEqual(status["queue_state"],"disabled_empty")
        self.assertFalse(status["can_send"])
        self.assertFalse(status["credential_loaded"])

    def test_revoked_owner_cannot_initialize(self):
        self.fx.fx.conn.execute(
            "UPDATE crm_users SET status='suspended' WHERE id='usr_new'")
        self.fx.fx.conn.commit()
        with self.assertRaises(INIT.QueueEnrollmentError):
            self.enroll()
        self.assertFalse(self.spec.queue_path.exists())

    def test_corruption_never_auto_corrected(self):
        self.enroll()
        self.spec.queue_path.write_bytes(b"damaged")
        with self.assertRaises(INIT.QueueEnrollmentError):
            self.enroll()
        self.assertEqual(self.spec.queue_path.read_bytes(),b"damaged")

    def test_queue_enrollment_never_modifies_formal_fixture_crm(self):
        before=Path(self.fx.db).read_bytes()
        self.enroll()
        self.assertEqual(before,Path(self.fx.db).read_bytes())


if __name__=="__main__":
    unittest.main()
