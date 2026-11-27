import unittest
from unittest.mock import patch

import initial_outreach_ai as IOAI


class InitialOutreachProviderRetryTests(unittest.TestCase):
    def setUp(self):
        self.old_status = IOAI.AIP.provider_status
        self.old_mode = IOAI.AIP.MODE
        self.old_generate = IOAI.AIP.generate_initial_outreach
        self.old_codex_request = IOAI.AIP._codex_request
        self.old_attempts = IOAI.AIP.INITIAL_OUTREACH_ATTEMPTS
        self.old_delay = IOAI.AIP.INITIAL_OUTREACH_RETRY_DELAY_SECONDS
        self.old_build = IOAI.build_context
        self.old_known = IOAI._all_known_codes
        self.old_validate = IOAI.LBC.validate_customer_facing_text

        IOAI.AIP.MODE = "codex"
        IOAI.AIP.provider_status = lambda: {
            "configured": True,
            "mode": "codex",
            "effective_model": "gpt-test",
        }
        # The receipt policy deliberately holds ambiguous paid outcomes;
        # old two-attempt fixtures predate that policy.
        IOAI.AIP.INITIAL_OUTREACH_ATTEMPTS = 1
        IOAI.AIP.INITIAL_OUTREACH_RETRY_DELAY_SECONDS = 0
        IOAI.build_context = lambda *args, **kwargs: ({
            "allowed_products": [{"code": "DBDPE"}],
            "luoke_business_context": {
                "product_policy": {"sellable_product_catalog": [{"code": "DBDPE"}]}
            },
            "strategy": {"gateway_mode": True},
            "product_matches": [{"code": "DBDPE", "match_type": "strong"}],
        }, "ctx-test")
        IOAI._all_known_codes = lambda conn: ["DBDPE"]
        IOAI.LBC.validate_customer_facing_text = lambda *args, **kwargs: []
        self.sender = patch("multi_sales_email_policy.ai_sender_context", return_value=None)
        self.sender.start()
        self.addCleanup(self.sender.stop)

    def tearDown(self):
        IOAI.AIP.provider_status = self.old_status
        IOAI.AIP.MODE = self.old_mode
        IOAI.AIP.generate_initial_outreach = self.old_generate
        IOAI.AIP._codex_request = self.old_codex_request
        IOAI.AIP.INITIAL_OUTREACH_ATTEMPTS = self.old_attempts
        IOAI.AIP.INITIAL_OUTREACH_RETRY_DELAY_SECONDS = self.old_delay
        IOAI.build_context = self.old_build
        IOAI._all_known_codes = self.old_known
        IOAI.LBC.validate_customer_facing_text = self.old_validate

    @staticmethod
    def _good():
        return {
            "summary": "specific prospect fit",
            "draft_strategy": "gateway referral",
            "personalization_basis": ["official website"],
            "focus_products": ["DBDPE"],
            "suggested_subject": "DBDPE sourcing contact",
            "suggested_body": (
                "Dear Team,\n\nI saw DBDPE in your portfolio. "
                "Could you connect me with the colleague responsible for sourcing?"
            ),
            "suggested_message": "Hello, could you connect me with the colleague responsible for DBDPE sourcing?",
            "confidence": 0.88,
            "risk_flags": [],
        }

    def test_codex_stderr_compacts_prompt_noise_to_terminal_error(self):
        noisy = """skill rules and customer history\nmore internal context\nERROR: Selected model is at capacity. Please try a different model.\ntokens used\n13,583"""
        self.assertEqual(
            IOAI.AIP._compact_codex_stderr(noisy),
            "Selected model is at capacity. Please try a different model.",
        )

    def test_email_gateway_hint_does_not_force_referral_or_question(self):
        result = self._good()
        result["suggested_subject"] = "Polymer additive supply options"
        result["suggested_body"] = "Hello, we supply polymer additives from China. Product details are available for your review."
        result["focus_products"] = []
        IOAI.AIP._codex_request = lambda *args, **kwargs: result
        out = IOAI.generate(None, "PRO-X", {"id":"CUS-SYNTHETIC"}, {}, "email", True)
        self.assertTrue(out["ok"], out)

    def test_codex_stderr_falls_back_to_last_meaningful_line(self):
        noisy = "first line\ntransport unavailable\ntokens used\n42"
        self.assertEqual(IOAI.AIP._compact_codex_stderr(noisy), "transport unavailable")

    def test_first_timeout_does_not_buy_a_second_request(self):
        calls = {"n": 0}

        def provider(context):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("Codex provider timed out after 180s")
            return self._good()

        IOAI.AIP._codex_request = lambda *args, **kwargs: provider(None)
        out = IOAI.generate(None, "PRO-X", {"id":"CUS-SYNTHETIC"}, {}, "email", True)

        self.assertFalse(out["ok"])
        self.assertEqual(out["failure_kind"], "provider_error")
        self.assertEqual(calls["n"], 1)
        self.assertNotIn("subject", out)
        self.assertNotIn("fallback", str(out).lower())

    def test_persistent_timeout_returns_retryable_provider_error_without_copy(self):
        calls = {"n": 0}

        def provider(context):
            calls["n"] += 1
            raise RuntimeError("Codex provider timed out")

        IOAI.AIP._codex_request = lambda *args, **kwargs: provider(None)
        out = IOAI.generate(None, "PRO-X", {"id":"CUS-SYNTHETIC"}, {}, "email", True)

        self.assertFalse(out["ok"])
        self.assertEqual(out["failure_kind"], "provider_error")
        self.assertTrue(out["retryable"])
        self.assertEqual(out["provider_attempts"], 1)
        self.assertEqual(calls["n"], 1)
        self.assertNotIn("subject", out)
        self.assertNotIn("body", out)

    def test_safety_block_does_not_retry_valid_provider_response(self):
        calls = {"n": 0}
        result = self._good()
        result["risk_flags"] = ["unsupported_customer_claim"]

        def provider(context):
            calls["n"] += 1
            return result

        IOAI.AIP.generate_initial_outreach = provider
        out = IOAI.generate(None, "PRO-X", {"id":"CUS-SYNTHETIC"}, {}, "email", True)

        self.assertFalse(out["ok"])
        self.assertEqual(out["failure_kind"], "safety_block")
        self.assertEqual(calls["n"], 1)


if __name__ == "__main__":
    unittest.main()
