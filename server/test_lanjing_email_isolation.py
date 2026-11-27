"""Mailbox identity is checked before importing replies or issuing queue calls."""
import os
import unittest
from unittest.mock import MagicMock, patch

import email_mcp_client as EMC


class LanjingEmailIsolationTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"CRM_ACTIVE_COMPANY": "LANJING",
                                          "CRM_MAILBOX_ID": "alex@lanjingchemical.com"})
        self.env.start(); self.addCleanup(self.env.stop)
        self.endpoint = patch.object(EMC, "BASE_URL", "http://127.0.0.1:4192")
        self.endpoint.start(); self.addCleanup(self.endpoint.stop)
        self.identity = {"ok": True, "company_id": "LANJING", "mailbox_id": "alex@lanjingchemical.com", "read_only": True}
        self.response = MagicMock(status_code=200)
        self.response.json.return_value = self.identity
        self.client = MagicMock()
        self.client.__enter__.return_value = self.client
        self.client.request.return_value = self.response
        self.network = patch.object(EMC.httpx, "Client", return_value=self.client)
        self.factory = self.network.start(); self.addCleanup(self.network.stop)

    def test_old_mail_service_never_receives_a_request(self):
        with patch.object(EMC, "BASE_URL", "http://127.0.0.1:4191"):
            with self.assertRaises(EMC.EmailMCPError):
                EMC._request("POST", "/imap/replies", {})
        self.factory.assert_not_called()

    def test_wrong_identity_blocks_reply_scan(self):
        self.response.json.return_value = {"ok": True, "company_id": "LUOKE", "mailbox_id": "alexli@luokechem.com"}
        with self.assertRaises(EMC.EmailMCPError):
            EMC._request("POST", "/imap/replies", {})
        self.assertEqual(self.client.request.call_count, 1)
        self.assertEqual(self.client.request.call_args.args[0], "GET")

    def test_readonly_service_cannot_dispatch_even_with_approved_payload(self):
        with self.assertRaisesRegex(EMC.EmailMCPError, "只读"):
            EMC._request("POST", "/email/send", {"approved": True})
        self.assertEqual(self.client.request.call_count, 1)

    def test_imap_scan_checks_identity_and_uses_same_isolated_service(self):
        self.assertTrue(EMC._request("POST", "/imap/readiness", {"folder": "INBOX"})["ok"])
        calls = self.client.request.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].args[:2], ("GET", "http://127.0.0.1:4192/health"))
        self.assertEqual(calls[1].args[:2], ("POST", "http://127.0.0.1:4192/imap/readiness"))


if __name__ == "__main__":
    unittest.main()
