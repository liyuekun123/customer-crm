import unittest
from unittest.mock import patch

import email_mcp_client as EMC


class _FakeResponse:
    status_code = 200

    def json(self):
        return {"ok": True, "status": "ready"}


class _FakeClient:
    captured = None

    def __init__(self, **kwargs):
        type(self).captured = dict(kwargs)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def request(self, method, url, json=None):
        return _FakeResponse()


class EmailMCPLoopbackProxyTests(unittest.TestCase):
    def test_loopback_bridge_ignores_system_and_vpn_proxy_environment(self):
        _FakeClient.captured = None
        with patch.object(EMC.httpx, "Client", _FakeClient):
            result = EMC._request("GET", "/health")
        self.assertTrue(result["ok"])
        self.assertIsNotNone(_FakeClient.captured)
        self.assertFalse(_FakeClient.captured.get("trust_env", True))


if __name__ == "__main__":
    unittest.main()
