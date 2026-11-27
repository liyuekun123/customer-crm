"""Static production-boundary checks for the Lanjing CRM launch scripts."""

from pathlib import Path
import os
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


class LanjingNetworkBoundaryTests(unittest.TestCase):
    def test_crm_backend_is_loopback_only(self):
        script = (ROOT / "launchd_crm.sh").read_text(encoding="utf-8")
        self.assertIn('export CRM_HOST="127.0.0.1"', script)
        self.assertNotIn('CRM_HOST:-0.0.0.0', script)

    def test_authenticated_gateway_targets_loopback_backend(self):
        script = (ROOT / "launchd_crm_auth_gateway.sh").read_text(encoding="utf-8")
        self.assertIn(
            'CRM_GATEWAY_UPSTREAM:-http://127.0.0.1:4180',
            script,
        )
        self.assertIn('CRM_GATEWAY_HOST:-127.0.0.1', script)

    def test_mobile_address_never_advertises_backend_lan_port(self):
        import router_views
        with patch.dict(os.environ, {"CRM_ACTIVE_COMPANY": "LANJING",
                                   "CRM_PUBLIC_URL": "https://crm.example.test"}):
            state = router_views.get_access()
        self.assertEqual(state["urls"], ["https://crm.example.test"])
        self.assertTrue(state["authentication_required"])
        self.assertEqual(state["items"], [])


if __name__ == "__main__":
    unittest.main()
