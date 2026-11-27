"""M730 per-account future Keychain metadata only, fake users/temp SQLite."""
from __future__ import annotations

import subprocess
import unittest
from types import SimpleNamespace

import multi_sales_mail_hub_commission_preflight_m730 as READY
import multi_sales_mail_hub_auth_readiness_m674 as META
from test_multi_sales_m728_smtp_contract import FutureSMTPIdentityTests


class DualAccountCommissionTests(unittest.TestCase):
    def setUp(self):
        fx=FutureSMTPIdentityTests("test_pair_contract_does_not_change_queues_or_formal_db")
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.fx=fx
        self.calls=[]
        self.present=set()
        self.error=None

    def runner(self,args,**kwargs):
        self.calls.append(tuple(args))
        self.assertEqual(args[:2],["/usr/bin/security","find-generic-password"])
        self.assertEqual(len(args),6)
        self.assertEqual(args[2],"-s")
        self.assertEqual(args[4],"-a")
        for forbidden in ("-w","-g","-p"):
            self.assertNotIn(forbidden,args)
        self.assertEqual(kwargs["stdout"],subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"],subprocess.DEVNULL)
        self.assertEqual(kwargs["timeout"],6)
        return SimpleNamespace(returncode=self.error if self.error is not None
                               else 0 if args[-1] in self.present else 44)

    def probe(self,owners=None):
        return READY.inspect_pair(
            self.fx.db,self.fx.root,
            self.fx.accounts if owners is None else owners,
            reader=META.KeychainMetadataReader(
                runner=self.runner,platform="darwin"),
            physical_map=self.fx.queue_map,
            inspect_keychain_metadata=True)

    def test_missing_both_items_remains_no_send(self):
        out=self.probe()
        self.assertTrue(out["ok"])
        self.assertFalse(out["both_future_items_present"])
        self.assertFalse(out["ready_to_switch"])
        self.assertFalse(out["ready_to_stop_4192"])
        self.assertFalse(out["can_send"])
        self.assertEqual(len(self.calls),2)
        self.assertTrue(out["distinct_future_keychain_namespaces"])
        for report in out["accounts"].values():
            self.assertIn("future_keychain_item_not_provisioned",
                          report["migration_blockers"])
            self.assertFalse(report["credential_value_read"])
            self.assertFalse(report["smtp_login_tested"])

    def test_one_item_present_still_blocked(self):
        self.present.add("iris@example.test")
        out=self.probe()
        self.assertFalse(out["both_future_items_present"])
        self.assertTrue(out["accounts"]["mail_iris"]["future_keychain_item_present"])
        self.assertIn("future_keychain_password_not_authenticated",
                      out["accounts"]["mail_iris"]["migration_blockers"])

    def test_both_present_not_proof_of_authentication(self):
        self.present.update(("alex@example.test","iris@example.test"))
        out=self.probe()
        self.assertTrue(out["both_future_items_present"])
        self.assertFalse(out["ready_to_switch"])
        self.assertFalse(out["can_send"])
        self.assertEqual(out["real_smtp_auth_attempts"],0)
        self.assertEqual(out["real_smtp_messages_sent"],0)

    def test_disabled_alex_is_blocker_regardless_of_item_presence(self):
        self.present.update(("alex@example.test","iris@example.test"))
        self.fx.fixture.conn.execute(
            "UPDATE channel_accounts SET enabled=0 WHERE id='mail_alex_lanjing'")
        self.fx.fixture.conn.commit()
        alex=self.probe()["accounts"]["mail_alex_lanjing"]
        self.assertEqual(alex["original_physical_port"],4192)
        self.assertFalse(alex["formal_mailbox_enabled"])
        self.assertIn("formal_mailbox_disabled_new_worker_denied",
                      alex["migration_blockers"])

    def test_foreign_owner_rejected_before_lookup(self):
        accounts=((self.fx.accounts[1][0],self.fx.accounts[0][1]),
                  self.fx.accounts[1])
        with self.assertRaises(READY.CommissionPreflightError):
            self.probe(accounts)
        self.assertEqual(self.calls,[])

    def test_permission_failure_not_missing_item(self):
        self.error=1
        with self.assertRaises(READY.CommissionPreflightError):
            self.probe()

    def test_legacy_pending_is_not_safe_cutover(self):
        self.fx.fixture.fixture.add_physical(
            self.fx.fixture.queue_paths[0],
            [("EML-FICT-OLD","pending",None,None)])
        alex=self.probe()["accounts"]["mail_alex_lanjing"]
        self.assertEqual(alex["old_physical_active_jobs"],1)
        self.assertIn("legacy_queue_has_active_jobs",
                      alex["migration_blockers"])

    def test_inspection_does_not_mutate_database_or_queues(self):
        tracked=(self.fx.db,*self.fx.fixture.queue_paths)
        before={p:p.stat().st_mtime_ns for p in tracked}
        self.probe()
        self.assertEqual(before,{p:p.stat().st_mtime_ns for p in tracked})

    def test_duplicate_accounts_rejected_before_lookup(self):
        with self.assertRaises(READY.CommissionPreflightError):
            self.probe((self.fx.accounts[0],self.fx.accounts[0]))
        self.assertEqual(self.calls,[])

    def test_default_structural_preflight_does_not_access_keychain(self):
        result=READY.inspect_pair(
            self.fx.db,self.fx.root,self.fx.accounts,
            physical_map=self.fx.queue_map)
        self.assertTrue(result["ok"])
        self.assertIsNone(result["both_future_items_present"])
        self.assertFalse(result["can_send"])
        self.assertEqual(self.calls,[])
        for report in result["accounts"].values():
            self.assertIsNone(report["future_keychain_item_present"])
            self.assertEqual(report["keychain_item_metadata_status"],"not_checked")
            self.assertIn("future_keychain_item_metadata_not_checked",
                          report["migration_blockers"])


if __name__=="__main__":
    unittest.main()
