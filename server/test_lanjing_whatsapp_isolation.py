"""A commissioned mailbox must never unlock the retired WhatsApp bridge."""
import io
import json
import os
import unittest
from unittest.mock import patch

import company_runtime_scope as SCOPE
import whatsapp_scheduler_client as WSC


class LanjingWhatsAppIsolationTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"CRM_ACTIVE_COMPANY": "LANJING",
            "CRM_OUTBOUND_BRAND": "lanjing", "CRM_LANJING_PRODUCTION_READY": "1",
            "CRM_LANJING_WA_READY": "0"})
        self.env.start(); self.addCleanup(self.env.stop)

    def test_email_activation_cannot_unlock_whatsapp(self):
        with patch.object(SCOPE, "outbound_transport_ready", return_value=True):
            self.assertEqual(SCOPE.block_request("POST", "/api/whatsapp-outbox/WAO-1/schedule"),
                             "lanjing_whatsapp_not_activated")

    def test_direct_history_lookup_and_cancel_never_contact_legacy_bridge(self):
        with patch.object(WSC, "_urlopen") as network:
            for operation in (WSC.health, lambda: WSC.create_history_job(phone_e164="+1234567890"),
                              lambda: WSC.create_phone_lookup("+1234567890"),
                              lambda: WSC.cancel_task(bridge_task_id="old-luoke-task")):
                with self.assertRaises(WSC.WhatsAppSchedulerError):
                    operation()
            network.assert_not_called()

    def ready_env(self):
        return patch.dict(os.environ, {"CRM_LANJING_WA_READY": "1",
            "WA_SCHEDULER_URL": "http://127.0.0.1:41740", "WA_SCHEDULER_TOKEN": "isolated-test-token",
            "WA_SCHEDULER_ACCOUNT_PHONE": "+8612345678900", "WA_SCHEDULER_QUEUE_ID": "LANJING"})

    def test_even_explicit_ready_flag_cannot_reuse_old_port(self):
        with self.ready_env(), patch.dict(os.environ, {"WA_SCHEDULER_URL": "http://127.0.0.1:41739"}):
            self.assertFalse(SCOPE.whatsapp_transport_ready())

    def test_wrong_account_identity_blocks_operation_after_health_only(self):
        response = io.BytesIO(json.dumps({"company_id": "LUOKE", "queue_id": "LANJING",
                                         "account_phone": "+8612345678900"}).encode())
        with self.ready_env(), patch.object(WSC, "BASE_URL", "http://127.0.0.1:41740"), \
                patch.object(WSC, "_urlopen", return_value=response) as network:
            with self.assertRaisesRegex(WSC.WhatsAppSchedulerError, "登录身份"):
                WSC.create_phone_lookup("+1234567890")
            self.assertEqual(network.call_count, 1)
            self.assertTrue(network.call_args.args[0].full_url.endswith("/health"))


if __name__ == "__main__":
    unittest.main()
