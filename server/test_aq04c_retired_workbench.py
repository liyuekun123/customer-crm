"""Retired trial workbench: isolated compatibility and UI regressions."""
import unittest
from pathlib import Path
from unittest.mock import patch
import aq04c_commercial_pilot as C

ROOT = Path(__file__).resolve().parent.parent

def proposal(cid):
    return {"candidate_id": cid, "revision": 1,
            "stage": "ready_for_explicit_outbox_handoff",
            "commercial_actuals": {"verified_replies": 0}}

class RetiredTrialTests(unittest.TestCase):
    def test_one_invalid_record_does_not_break_legacy_list(self):
        def prepared(conn, cid):
            if cid == C.PILOT[0]:
                raise ValueError("buyer identity/category preflight not ready")
            return proposal(cid)
        with patch.object(C, "scope"), patch.object(C, "_prepared", side_effect=prepared):
            out = C.get_all(None)
            self.assertEqual(out["cohort_size"], 3)
            self.assertEqual(out["available_count"], 2)
            self.assertEqual(out["blocked_count"], 1)
            self.assertEqual(out["blocked_items"][0]["candidate_id"], C.PILOT[0])
            self.assertFalse(out["blocked_items"][0]["outbound_authorized"])
            self.assertEqual(out["ready_for_handoff"], 2)
            self.assertFalse(out["automatic_send"])
            with self.assertRaises(ValueError):
                C.get_one(None, C.PILOT[0])

    def test_all_blocked_is_not_server_failure_or_authorization(self):
        with patch.object(C, "scope"), patch.object(C, "_prepared", side_effect=ValueError("not ready")):
            out = C.get_all(None)
        self.assertEqual(out["items"], [])
        self.assertEqual(out["blocked_count"], 3)
        self.assertEqual(out["ready_for_handoff"], 0)
        self.assertFalse(out["outbound_authorized"])

    def test_scope_and_unexpected_errors_are_not_swallowed(self):
        with patch.object(C, "scope", side_effect=ValueError("wrong scope")):
            with self.assertRaises(ValueError):
                C.get_all(None)
        with patch.object(C, "scope"), patch.object(C, "_prepared", side_effect=RuntimeError("unexpected")):
            with self.assertRaises(RuntimeError):
                C.get_all(None)

    def test_workbench_no_fixed_pilot_calls_and_v3_retained(self):
        js = (ROOT / "web/app.js").read_text()
        html = (ROOT / "web/index.html").read_text()
        for token in ("loadAq04cPilotBoard", "loadAq04bPilotSummary",
                      "loadAq04bFeedbackPanel", "/aq04c-commercial-pilot",
                      "/aq04d-handoff", "aq02cPilot"):
            self.assertNotIn(token, js)
        self.assertNotIn("aq04cPilotBoard", html)
        self.assertNotIn("aq04bPilotSummary", html)
        self.assertIn("/api/daily-acquisition/workbench", js)
        self.assertIn("/add-to-customer-pool", js)
        self.assertIn("commercial-feedback-v3", js)
        self.assertIn("health-v3", js)
