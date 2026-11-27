"""M743 synthetic-only and live-blocker read-only formatter tests."""
from __future__ import annotations
import unittest
from scripts import m743_audit_production_writer_readonly as AUDIT


class LiveWriterBlockerReportTests(unittest.TestCase):
    def fake(self):
        shadow={"ok":True,"can_send":False,"legacy_snapshots_stable":True}
        old={
            "ok":True,"can_send":False,"physical_pending_snapshot":9,
            "physical_sent_unproven":69,"pending_legacy_exception_count":0,
            "observations_stable":True,
            "historical_sent_breakdown":{
                "physical_sent":284,"exact_strong_match":215,
                "missing_formal_owner":65,"no_formal_crm_job":4},
            "snapshot":{"classifications":{
                "legacy_unbound_verified_correspondence":9}},
        }
        health={"known":True,"outbound_enabled":True,
                "scheduler_running":True}
        return shadow,old,health

    def test_real_active_scheduler_blocks_cutover_without_disclosing_mail(self):
        report=AUDIT.summarize(*self.fake())
        self.assertEqual(report["legacy_in_flight"],9)
        self.assertEqual(report["historical_sent_unproven"],69)
        self.assertIn("4192_is_still_active_sender",report["blockers"])
        self.assertFalse(report["production_switch_ready"])
        self.assertFalse(report["can_stop_4192"])
        self.assertFalse(report["can_send"])
        self.assertNotIn("EML-FICT-",str(report))

    def test_even_zero_pending_and_stopped_health_does_not_prove_fence(self):
        shadow,old,health=self.fake()
        old["physical_pending_snapshot"]=0
        old["physical_sent_unproven"]=0
        health["outbound_enabled"]=False
        health["scheduler_running"]=False
        report=AUDIT.summarize(shadow,old,health)
        self.assertNotIn("4192_is_still_active_sender",report["blockers"])
        self.assertIn("live_4192_writer_not_instrumented_with_shared_fence",
                      report["blockers"])
        self.assertFalse(report["production_switch_ready"])

    def test_unknown_health_is_never_treated_as_stopped(self):
        shadow,old,health=self.fake()
        health={"known":False,"outbound_enabled":None,"scheduler_running":None}
        report=AUDIT.summarize(shadow,old,health)
        self.assertIn("4192_health_unavailable_no_assumption_of_stop",
                      report["blockers"])

    def test_changed_snapshot_blocks_and_missing_evidence_rejected(self):
        shadow,old,health=self.fake()
        shadow["legacy_snapshots_stable"]=False
        report=AUDIT.summarize(shadow,old,health)
        self.assertIn("legacy_snapshot_changed",report["blockers"])
        with self.assertRaises(AUDIT.LiveCutoverEvidenceError):
            AUDIT.summarize(None,old,health)
        shadow["can_send"]=True
        with self.assertRaises(AUDIT.LiveCutoverEvidenceError):
            AUDIT.summarize(shadow,old,health)


if __name__=="__main__":
    unittest.main()
