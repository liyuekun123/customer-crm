import json
import unittest

import task_rule_policy as TRP


class TaskRulePolicyTests(unittest.TestCase):
    def test_action_enum_matches_p2_contract(self):
        self.assertEqual(
            TRP.ACTION_ENUM,
            (
                "analyze_reply",
                "prepare_followup",
                "prepare_referral",
                "research_contact",
                "retry_contact",
                "disable_bounced_contact",
                "pause_customer",
                "low_frequency",
                "close_customer_cycle",
                "re_score_customer",
                "prepare_email",
                "prepare_whatsapp",
                "human_review",
            ),
        )

    def test_policy_round_trip_uses_only_standard_actions(self):
        policy = {
            "on_reply": "analyze_reply",
            "on_no_reply": "prepare_followup",
            "on_bounce": "disable_bounced_contact",
            "on_no_contact": "research_contact",
            "after_max_attempts": "low_frequency",
            "channel": "email",
            "allow_channel_switch": False,
            "requires_approval": True,
        }
        encoded = TRP.policy_to_json(policy)
        decoded = json.loads(encoded)
        self.assertEqual(decoded, TRP.normalize_policy(policy))
        self.assertTrue(decoded["requires_approval"])
        self.assertFalse(decoded["allow_channel_switch"])

    def test_policy_defaults_fail_closed(self):
        policy = TRP.normalize_policy({"on_no_reply": "prepare_followup"})
        self.assertTrue(policy["requires_approval"])
        self.assertFalse(policy["allow_channel_switch"])

    def test_old_macro_action_strings_are_rejected(self):
        for action in (
            "analyze_and_prepare_reply",
            "prepare_short_followup",
            "disable_and_research",
        ):
            with self.subTest(action=action):
                with self.assertRaises(TRP.TaskRulePolicyError):
                    TRP.normalize_policy({"on_reply": action})

    def test_unknown_key_and_non_boolean_safety_flags_are_rejected(self):
        with self.assertRaises(TRP.TaskRulePolicyError):
            TRP.normalize_policy({"on_reply": "analyze_reply", "send": True})
        with self.assertRaises(TRP.TaskRulePolicyError):
            TRP.normalize_policy({"allow_channel_switch": 1})
        with self.assertRaises(TRP.TaskRulePolicyError):
            TRP.normalize_policy({"requires_approval": "false"})

    def test_invalid_json_or_channel_fails_closed(self):
        bad_json = TRP.policy_snapshot("{not-json")
        self.assertTrue(bad_json["present"])
        self.assertFalse(bad_json["valid"])
        self.assertIsNone(bad_json["policy"])
        with self.assertRaises(TRP.TaskRulePolicyError):
            TRP.normalize_policy({"channel": "sms"})

    def test_normalize_task_rule_returns_db_ready_fields(self):
        fields = TRP.normalize_task_rule(
            task_type="no_reply_followup",
            trigger_type="due_at",
            trigger_at="2026-10-02 10:00:00",
            max_attempts=2,
            policy={
                "on_reply": "analyze_reply",
                "on_no_reply": "prepare_followup",
                "channel": "email",
            },
            auto_policy="prepare_followup",
            source_task_id="TSK-0001",
        )
        self.assertEqual(fields["rule_version"], TRP.TASK_RULE_VERSION)
        self.assertEqual(fields["attempt_index"], 0)
        self.assertEqual(fields["max_attempts"], 2)
        self.assertEqual(fields["requires_approval"], 1)
        self.assertEqual(fields["auto_policy"], "prepare_followup")
        self.assertEqual(
            json.loads(fields["policy_json"])["on_reply"], "analyze_reply"
        )
        self.assertFalse(
            json.loads(fields["policy_json"])["allow_channel_switch"]
        )

    def test_task_rule_rejects_ambiguous_identifiers_and_attempts(self):
        with self.assertRaises(TRP.TaskRulePolicyError):
            TRP.normalize_task_rule(task_type="No Reply")
        with self.assertRaises(TRP.TaskRulePolicyError):
            TRP.normalize_task_rule(
                task_type="no_reply_followup", attempt_index=3, max_attempts=2
            )
        with self.assertRaises(TRP.TaskRulePolicyError):
            TRP.normalize_task_rule(
                task_type="no_reply_followup", auto_policy="send_now"
            )

    def test_contract_snapshot_is_safe_and_stable(self):
        contract = TRP.contract_snapshot()
        self.assertEqual(contract["rule_version"], "task-rule-v1")
        self.assertEqual(contract["actions"], list(TRP.ACTION_ENUM))
        self.assertTrue(contract["defaults"]["requires_approval"])
        self.assertFalse(contract["defaults"]["allow_channel_switch"])

    def test_empty_policy_is_valid_but_still_safe(self):
        self.assertEqual(
            TRP.normalize_policy(None),
            {"allow_channel_switch": False, "requires_approval": True},
        )
        self.assertEqual(
            TRP.policy_snapshot(None),
            {"present": False, "valid": True, "policy": None, "error": None},
        )


if __name__ == "__main__":
    unittest.main()
