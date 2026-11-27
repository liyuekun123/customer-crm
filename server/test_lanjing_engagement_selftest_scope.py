"""Owner-only engagement E2E does not weaken ordinary customer country rules."""
import json
import unittest

import lanjing_internal_delivery_selftest as SELFTEST
import lanjing_initial_outreach_service as OUTREACH


class OwnerEngagementSelftestScope(unittest.TestCase):
    def test_exact_recipient_owner_and_metadata_required(self):
        row = {
            "customer_id": "CUS-0281", "contact_id": "CON-0405",
            "to_addr": "liyuekunqd@gmail.com", "cc": None,
            "sales_owner_user_id": "usr_alex",
            "mailbox_account_id": "mail_alex_lanjing",
            "subject": "[SELF TEST] Lanjing CRM engagement tracking - 2026-11-17",
            "ai_metadata_json": json.dumps({"manual_recipient_authorization": {
                "source": "crm_user_editor", "addresses": ["liyuekunqd@gmail.com"]}}),
            "attachments_json": "[]",
        }
        self.assertTrue(SELFTEST.is_selftest(row))
        for change in ({"to_addr": "client@example.com"},
                       {"contact_id": "CON-9999"},
                       {"sales_owner_user_id": "usr_iris"},
                       {"subject": "Ordinary prospect email"},
                       {"cc": "other@example.com"},
                       {"attachments_json": '["invoice.pdf"]'},
                       {"ai_metadata_json": "{}"}):
            with self.subTest(change=change):
                self.assertFalse(SELFTEST.is_selftest({**row, **change}))

    def test_china_country_exception_only_for_exact_owner_selftest(self):
        customer = {"country": "中国", "status": "待开发", "excluded": 0,
                    "merged_into": None, "lifecycle_source": None}
        history = {"restrictions": [], "historical_only": {}}
        self.assertIn("客户国家在排除范围",
                      OUTREACH._restriction_errors(customer, history))
        self.assertNotIn("客户国家在排除范围",
                         OUTREACH._restriction_errors(
                             customer, history, owner_selftest=True))
        blocked = {**history, "restrictions": [{"severity": "hard_block",
                                                "channel": "all",
                                                "evidence_ref": "opt_out"}]}
        self.assertIn("历史收件人限制：opt_out",
                      OUTREACH._restriction_errors(
                          customer, blocked, owner_selftest=True))


if __name__ == "__main__":
    unittest.main()
