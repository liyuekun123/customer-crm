"""M731 non-mutating legacy physical queue handover fence regression."""
from __future__ import annotations

import unittest

import multi_sales_mail_hub_cutover_fence_m731 as GATE
from test_multi_sales_m728_smtp_contract import FutureSMTPIdentityTests


class CutoverFenceTests(unittest.TestCase):
    def setUp(self):
        fixture=FutureSMTPIdentityTests(
            "test_pair_contract_does_not_change_queues_or_formal_db")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture

    def run_audit(self,observer=None,owners=None):
        return GATE.inspect_twice(
            self.fx.db,self.fx.root,
            owners or self.fx.accounts,observer=observer,
            physical_map=self.fx.queue_map)

    def test_stable_empty_queues_still_not_safe_to_cutover(self):
        result=self.run_audit()
        self.assertTrue(result["ok"])
        self.assertTrue(result["observations_stable"])
        self.assertFalse(result["may_stop_4192"])
        self.assertFalse(result["can_execute_cutover"])
        self.assertFalse(result["can_send"])
        for item in result["accounts"].values():
            self.assertFalse(item["legacy_sender_frozen"])
            self.assertFalse(item["may_copy_old_queue"])
            self.assertFalse(item["may_replay_unproven_delivery"])
            self.assertIn("legacy_writer_exclusion_fence_not_acquired",
                          item["cutover_blockers"])

    def test_live_legacy_queue_change_between_reads_is_detected(self):
        alex_queue=self.fx.fixture.queue_paths[0]
        def change():
            self.fx.fixture.fixture.add_physical(
                alex_queue,[("EML-NEW-WAITING","pending",None,None)])
        result=self.run_audit(observer=change)
        self.assertFalse(result["observations_stable"])
        alex=result["accounts"]["mail_alex_lanjing"]
        iris=result["accounts"]["mail_iris"]
        self.assertFalse(alex["observations_equal"])
        self.assertTrue(iris["observations_equal"])
        self.assertEqual(alex["latest"]["physical_in_flight"],1)
        self.assertIn("live_legacy_queue_changed_between_audits",
                      alex["cutover_blockers"])
        self.assertIn("legacy_sender_has_in_flight_work",
                      alex["cutover_blockers"])

    def test_preexisting_pending_cannot_qualify_as_drained(self):
        self.fx.fixture.fixture.add_physical(
            self.fx.fixture.queue_paths[0],
            [("EML-ALREADY-PENDING","pending",None,None)])
        result=self.run_audit()
        alex=result["accounts"]["mail_alex_lanjing"]
        self.assertTrue(alex["observations_equal"])
        self.assertIn("legacy_sender_has_in_flight_work",
                      alex["cutover_blockers"])
        self.assertFalse(alex["may_stop_old_worker"])

    def test_duplicate_external_id_is_explicitly_rejected(self):
        self.fx.fixture.fixture.add_physical(
            self.fx.fixture.queue_paths[0],
            [("EML-DUPLICATE","sent",None,None),
             ("EML-DUPLICATE","sent",None,None)])
        result=self.run_audit()
        alex=result["accounts"]["mail_alex_lanjing"]
        self.assertGreater(alex["latest"]["physical_duplicate_external_id"],0)
        self.assertIn("legacy_message_id_uniqueness_not_proven",
                      alex["cutover_blockers"])
        self.assertIn("sent_history_not_fully_reconciled_no_replay",
                      alex["cutover_blockers"])

    def test_wrong_owner_never_returns_someone_elses_status(self):
        bad=((self.fx.accounts[1][0],self.fx.accounts[0][1]),
             self.fx.accounts[1])
        with self.assertRaises(GATE.CutoverFenceError):
            self.run_audit(owners=bad)

    def test_same_owner_or_same_mailbox_is_not_two_accounts(self):
        with self.assertRaises(GATE.CutoverFenceError):
            self.run_audit(owners=(
                self.fx.accounts[0],self.fx.accounts[0]))

    def test_readonly_two_passes_does_not_touch_db_files(self):
        paths=(self.fx.db,*self.fx.fixture.queue_paths)
        stamps={path:path.stat().st_mtime_ns for path in paths}
        self.run_audit()
        self.assertEqual(stamps,{path:path.stat().st_mtime_ns for path in paths})

    def test_fake_account_is_never_authorized_to_send(self):
        result=self.run_audit()
        self.assertFalse(result["can_send"])
        self.assertEqual(result["smtp_operations"],0)
        self.assertEqual(result["crm_business_writes"],0)
        self.assertEqual(result["queue_writes"],0)
        self.assertFalse(result["credential_metadata_checked"])


if __name__=="__main__":
    unittest.main()
