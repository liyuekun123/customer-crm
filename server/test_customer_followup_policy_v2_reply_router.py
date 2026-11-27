import unittest
from unittest.mock import patch
import customer_followup_policy_v2_reply_router as R


class ReplyRouterTests(unittest.TestCase):
    def test_direct_quote_routes_commercial(self):
        with patch.object(R.AUDIT, "audit_customer", return_value={
            "in_scope": True, "suggested_disposition": "quote_requested",
            "confidence": "high", "evidence_level": "customer_inbound",
        }):
            out=R.route_customer(object(), "CUS-X")
        self.assertEqual(out["route"], "commercial_opportunity")
        self.assertEqual(out["next_action"], "prepare_quote")
        self.assertTrue(out["authoritative_candidate"])

    def test_status_reason_cannot_route_automatically(self):
        with patch.object(R.AUDIT, "audit_customer", return_value={
            "in_scope": True, "suggested_disposition": "quote_requested",
            "confidence": "high", "evidence_level": "status_reason",
        }):
            out=R.route_customer(object(), "CUS-X")
        self.assertEqual(out["next_action"], "human_review")
        self.assertFalse(out["authoritative_candidate"])

    def test_local_source_routes_nurture(self):
        with patch.object(R.AUDIT, "audit_customer", return_value={
            "in_scope": True, "suggested_disposition": "local_source",
            "confidence": "high", "evidence_level": "customer_inbound",
        }):
            out=R.route_customer(object(), "CUS-X")
        self.assertEqual(out["route"], "nurture")
        self.assertEqual(out["next_action"], "suppress_cold_cadence")

    def test_low_confidence_fails_to_human_review(self):
        with patch.object(R.AUDIT, "audit_customer", return_value={
            "in_scope": True, "suggested_disposition": "interest_general",
            "confidence": "low", "evidence_level": "lifecycle_fallback",
        }):
            out=R.route_customer(object(), "CUS-X")
        self.assertEqual(out["next_action"], "human_review")


if __name__ == "__main__":
    unittest.main()
