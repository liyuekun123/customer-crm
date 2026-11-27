"""M6-66 per-account Keychain metadata and safe pilot rollback; fake only."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import unittest
from dataclasses import replace
from unittest.mock import patch

import multi_sales_mail_hub_keychain_m666 as KEYS
import multi_sales_mail_hub_pilot_m666 as PILOT
from test_multi_sales_m664_signed_handoff import SignedTwoLedgerTests


class KeychainAndCanaryTests(unittest.TestCase):
    def setUp(self):
        fixture=SignedTwoLedgerTests(
            "test_three_accounts_independent_signed_receipts_and_no_smtp")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        self.calls=[]
        def fake_security(args,**kwargs):
            self.calls.append((list(args),dict(kwargs)))
            # Mock ONLY. No real Keychain command executes.
            digest=hashlib.sha256(
                ("fictional-m666-key-for-"+args[3]).encode()).hexdigest()
            return subprocess.CompletedProcess(
                args,0,stdout=digest.encode()+b"\n",stderr=b"")
        self.reader=KEYS.KeychainSigningReader(
            runner=fake_security,platform="darwin")
        self.specs=[self.fx.fx.fx.spec(i) for i in range(3)]
        for spec in self.specs:
            KEYS.install_synthetic_policy(spec,
                (("e1","verify_only"),("e2","active")),
                test_mode=True)

    def sign(self,i,purpose="request"):
        return KEYS.sign_readonly(self.specs[i],reader=self.reader,
                                  purpose=purpose,
                                  payload={"source":"synthetic",
                                           "email_id":self.fx.fx.eid(i)})

    def settle_customer(self,index):
        self.fx.db.execute("""DELETE FROM personal_email_handoff_intents
             WHERE mailbox_account_id=?""",(self.specs[index].account_id,))
        self.fx.db.commit()

    def test_three_accounts_have_distinct_nonlegacy_signing_descriptors(self):
        services=set()
        for i in range(3):
            spec=self.specs[i]
            ref=KEYS.reference(spec,"e2")
            self.assertEqual(ref.account,spec.sender)
            self.assertEqual(ref.account_id,spec.account_id)
            self.assertNotEqual(ref.service,spec.keychain_service)
            self.assertNotIn("crm.pilot.session",ref.service)
            services.add(ref.service)
            signed=self.sign(i)
            self.assertFalse(signed["can_send"])
            verified=KEYS.verify_readonly(
                spec,signed,reader=self.reader,
                purpose="request",new_operation=True)
            self.assertEqual(verified["source"],"synthetic")
        self.assertEqual(len(services),3)
        self.assertTrue(all(call[1]["capture_output"] for call in self.calls))
        self.assertTrue(all(call[1]["timeout"]==10 for call in self.calls))
        self.assertTrue(all(len(call[0])==7 for call in self.calls))
        self.assertTrue(all(call[0][0]=="/usr/bin/security"
                            for call in self.calls))

    def test_old_request_rejected_after_rotation_old_receipt_verifiable(self):
        spec=self.specs[0]
        KEYS.install_synthetic_policy(spec,
            (("e1","active"),("e2","verify_only")),test_mode=True)
        old_request=self.sign(0,"request")
        old_receipt=self.sign(0,"receipt")
        KEYS.install_synthetic_policy(spec,
            (("e1","verify_only"),("e2","active")),test_mode=True)
        with self.assertRaisesRegex(KEYS.SigningKeyError,"epoch"):
            KEYS.verify_readonly(spec,old_request,reader=self.reader,
                        purpose="request",new_operation=True)
        accepted=KEYS.verify_readonly(
            spec,old_receipt,reader=self.reader,
            purpose="receipt",new_operation=False)
        self.assertEqual(accepted["source"],"synthetic")
        KEYS.install_synthetic_policy(spec,
            (("e1","revoked"),("e2","active")),test_mode=True)
        with self.assertRaises(KEYS.SigningKeyError):
            KEYS.verify_readonly(spec,old_receipt,reader=self.reader,
                        purpose="receipt",new_operation=False)

    def test_wrong_account_or_purpose_denied_before_real_credentials(self):
        signed=self.sign(1)
        with self.assertRaises(KEYS.SigningKeyError):
            KEYS.verify_readonly(self.specs[0],signed,
                reader=self.reader,purpose="request",new_operation=True)
        with self.assertRaises(KEYS.SigningKeyError):
            KEYS.verify_readonly(self.specs[1],signed,
                reader=self.reader,purpose="receipt",new_operation=True)
        altered={**signed,"payload":{"source":"tampered"}}
        with self.assertRaises(KEYS.SigningKeyError):
            KEYS.verify_readonly(self.specs[1],altered,
                reader=self.reader,purpose="request",new_operation=True)

    def test_forged_keychain_reference_is_denied_before_subprocess(self):
        original=KEYS.reference(self.specs[0],"e2")
        starting=len(self.calls)
        for forged in (
            replace(original,account_id=self.specs[1].account_id),
            replace(original,sender=self.specs[1].sender),
            replace(original,service=self.specs[0].keychain_service),
            replace(original,owner_user_id="incorrect_employee"),
        ):
            with self.assertRaises(KEYS.SigningKeyError):
                self.reader.read(forged)
        self.assertEqual(starting,len(self.calls))

    def test_keychain_missing_or_timeout_does_not_disclose_secret(self):
        def timeout(args,**kwargs):
            raise subprocess.TimeoutExpired(
                args,10,output=b"nonpublic-secret-synthetic")
        reader=KEYS.KeychainSigningReader(runner=timeout,platform="darwin")
        with self.assertRaises(KEYS.SigningKeyError) as caught:
            KEYS.sign_readonly(self.specs[0],reader=reader,
                         purpose="request",payload={"id":"fake"})
        self.assertNotIn("nonpublic-secret",str(caught.exception))
        self.assertEqual(str(caught.exception),"Signing key unavailable")
        with self.assertRaises(KEYS.SigningKeyError):
            KEYS.KeychainSigningReader(runner=timeout,platform="linux").read(
                KEYS.reference(self.specs[0],"e2"))

    def test_real_account_test_provision_and_pilot_activation_blocked(self):
        spec=replace(self.specs[0],sender="alex@lanjingchemical.com")
        with self.assertRaises(KEYS.SigningKeyError):
            KEYS.install_synthetic_policy(
                spec,(("e1","active"),),test_mode=True)
        with self.assertRaises(PILOT.PilotGateError):
            PILOT.simulate_rollback(spec,test_mode=True)
        with self.assertRaises(PILOT.PilotGateError):
            PILOT.forbid_real_pilot(spec)

    def test_pilot_readiness_requires_no_outstanding_mail_and_real_release_false(self):
        spec=self.specs[2]
        prior=PILOT.assess_readonly(self.fx.fx.fx.db,spec)
        self.assertIn("crm_handoff_needs_reconciliation",
                      prior["readiness_reasons"])
        self.assertFalse(prior["production_release_authorized"])
        self.assertFalse(prior["can_send"])
        self.settle_customer(2)
        after=PILOT.assess_readonly(self.fx.fx.fx.db,spec)
        self.assertEqual(after["readiness_reasons"],[])
        self.assertTrue(after["diagnostic_prerequisites_passed"])
        self.assertFalse(after["real_keychain_checked"])
        self.assertFalse(after["physical_smtp_gate_live"])
        self.assertFalse(after["can_send"])

    def test_three_running_workers_report_only_own_signed_policy_readiness(self):
        for index in range(3):
            self.settle_customer(index)
            result=self.fx.fx.fx.fx._req(index,action="pilot_readiness")
            self.assertTrue(result["diagnostic_prerequisites_passed"],result)
            self.assertEqual(result["account_id"],self.specs[index].account_id)
            self.assertEqual(result["owner_user_id"],self.specs[index].owner_user_id)
            self.assertEqual(result["active_key_epoch"],"e2")
            self.assertFalse(result["can_send"])
            self.assertFalse(result["production_release_authorized"])

    def test_synthetic_pilot_enable_and_rollback_uses_private_control_only(self):
        spec=self.specs[0]
        self.settle_customer(0)
        diag=PILOT.simulate_diagnostic(
            self.fx.fx.fx.db,spec,test_mode=True)
        self.assertEqual(diag["state"],"diagnostic")
        self.assertFalse(diag["smtp_send_enabled"])
        rollback=PILOT.simulate_rollback(spec,test_mode=True)
        self.assertEqual(rollback["state"],"disabled")
        self.assertEqual(rollback["quarantined_jobs"],0)
        self.assertEqual(rollback["unresolved_delivery"],0)
        self.assertFalse(rollback["production_release_authorized"])

    def test_rollback_quarantines_queued_but_never_erases_unknown_delivery(self):
        for i in (1,2):
            self.fx.signed_ok(i)
        self.fx.db.execute("""UPDATE personal_email_handoff_intents
           SET state='delivery_unknown' WHERE email_id=?""",
           (self.fx.fx.eid(2),))
        self.fx.db.commit()
        self.fx.signed_ok(2,"uncertain")
        first=PILOT.simulate_rollback(self.specs[1],test_mode=True)
        self.assertEqual(first["quarantined_jobs"],1)
        self.assertEqual(first["unresolved_delivery"],0)
        second=PILOT.simulate_rollback(self.specs[2],test_mode=True)
        self.assertEqual(second["quarantined_jobs"],0)
        self.assertEqual(second["unresolved_delivery"],1)
        self.assertEqual(second["next_action"],"manual_reconcile_no_retry")
        with sqlite3.connect(self.specs[1].queue_path) as queue:
            self.assertEqual(queue.execute(
               "SELECT state FROM m664_offline_handoffs").fetchone()[0],
               "cancelled")
        with sqlite3.connect(self.specs[2].queue_path) as queue:
            self.assertEqual(queue.execute(
               "SELECT state FROM m664_offline_handoffs").fetchone()[0],
               "delivery_unknown")

    def test_unknown_inflight_stops_pilot_readiness_after_key_config(self):
        spec=self.specs[1]
        self.fx.signed_ok(1)
        self.settle_customer(1)
        result=PILOT.assess_readonly(self.fx.fx.fx.db,spec)
        self.assertIn("private_queue_unsettled_or_cross_account",
                      result["readiness_reasons"])
        with self.assertRaises(PILOT.PilotGateError):
            PILOT.simulate_diagnostic(self.fx.fx.fx.db,spec,test_mode=True)

    def test_missing_key_policy_blocks_readiness(self):
        spec=self.specs[0]
        with sqlite3.connect(spec.control_path) as conn:
            conn.execute("DELETE FROM m666_signing_key_epochs")
            conn.commit()
        report=PILOT.assess_readonly(self.fx.fx.fx.db,spec)
        self.assertIn("signing_key_policy_not_commissioned",
                      report["readiness_reasons"])
        self.assertFalse(report["diagnostic_prerequisites_passed"])

    def test_no_test_mode_cannot_mutate_queue_or_signing_policy(self):
        spec=self.specs[0]
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(KEYS.SigningKeyError):
                KEYS.install_synthetic_policy(
                   spec,(("e1","active"),),test_mode=True)
            with self.assertRaises(PILOT.PilotGateError):
                PILOT.simulate_rollback(spec,test_mode=True)


if __name__=="__main__":
    unittest.main()
