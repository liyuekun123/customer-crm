import os
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import email_ai_provider as AIP


class EmailAIProviderSettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="provider-settings-")
        self.old_path = AIP.RUNTIME_SETTINGS_PATH
        self.old_model = AIP.MODEL
        self.old_bin = AIP.CODEX_BIN
        AIP.RUNTIME_SETTINGS_PATH = Path(self.tmp.name) / "settings.json"
        AIP.MODEL = "gpt-env-sol"

    def tearDown(self):
        AIP.RUNTIME_SETTINGS_PATH = self.old_path
        AIP.MODEL = self.old_model
        AIP.CODEX_BIN = self.old_bin
        self.tmp.cleanup()

    def test_saved_model_overrides_environment_and_persists(self):
        self.assertEqual(AIP.current_model(), "gpt-env-sol")
        out = AIP.save_provider_model("gpt-6.1-sol")
        self.assertEqual(out["model"], "gpt-6.1-sol")
        self.assertEqual(out["saved_model"], "gpt-6.1-sol")
        self.assertEqual(AIP.current_model(), "gpt-6.1-sol")
        self.assertTrue(AIP.RUNTIME_SETTINGS_PATH.is_file())

    def test_invalid_model_id_fails_closed(self):
        for value in ("", "gpt 6.1", "--model", "x/../../bad"):
            with self.subTest(value=value):
                with self.assertRaises(AIP.EmailAIError):
                    AIP.save_provider_model(value)

    def test_legacy_defaults_and_crm_overrides_are_independent(self):
        with patch.object(AIP, "_codex_default_setting", return_value="high"):
            self.assertEqual(AIP.current_reasoning_effort(), "high")
            self.assertEqual(AIP.current_reasoning_effort("classify_inbound_inquiry_v1"), "medium")
            self.assertEqual(AIP.current_reasoning_effort("generate_initial_outreach_v1"), "medium")
            self.assertEqual(AIP.current_reasoning_effort("generate_linkedin_outreach_v1"), "medium")
            out = AIP.save_provider_settings(
                model="gpt-6.1-sol", default_reasoning_effort="low",
                initial_outreach_reasoning_effort="xhigh",
            )
            self.assertEqual(out["saved_default_reasoning_effort"], "low")
            self.assertEqual(out["saved_initial_outreach_reasoning_effort"], "xhigh")
            self.assertEqual(out["model"], "gpt-6.1-sol")
            self.assertEqual(AIP.current_reasoning_effort("classify_inbound_inquiry_v1"), "low")
            self.assertEqual(AIP.current_reasoning_effort("classify_prospect_relevance_v1"), "low")
            self.assertEqual(AIP.current_reasoning_effort("generate_initial_outreach_v1"), "xhigh")
            self.assertEqual(AIP.current_reasoning_effort("generate_linkedin_outreach_v1"), "xhigh")
            self.assertEqual(AIP.provider_status()["default_reasoning_effort"], "low")
            self.assertEqual(AIP.provider_status()["initial_outreach_reasoning_effort"], "xhigh")
            saved = json.loads(AIP.RUNTIME_SETTINGS_PATH.read_text(encoding="utf-8"))
            self.assertNotIn("codex_global_config", saved)
            self.assertEqual(saved["default_reasoning_effort"], "low")

    def test_invalid_reasoning_effort_rejects_entire_multi_field_save(self):
        AIP.save_provider_settings(model="gpt-6-sol",enabled=True)
        before = AIP.RUNTIME_SETTINGS_PATH.read_bytes()
        for invalid in ("ultra", "max", "HIGH", "", "low --unsafe", 4, None):
            if invalid is None:
                continue  # None means "field not supplied" for PATCH-style updates.
            with self.subTest(value=invalid):
                with self.assertRaises(AIP.EmailAIError):
                    AIP.save_provider_settings(
                        model="gpt-6.1-sol",
                        default_reasoning_effort=invalid,
                        initial_outreach_reasoning_effort="high",
                    )
                self.assertEqual(AIP.RUNTIME_SETTINGS_PATH.read_bytes(), before)
        self.assertEqual(AIP.current_model(), "gpt-6-sol")

    def test_cli_effort_override_matches_receipt_effort_for_all_task_types(self):
        AIP.save_provider_settings(
            default_reasoning_effort="low",
            initial_outreach_reasoning_effort="xhigh"
        )
        scopes = {
            "classify_inbound_inquiry_v1": "low",
            "classify_prospect_relevance_v1": "low",
            "generate_customer_followup_v1": "low",
            "generate_initial_outreach_v1": "xhigh",
            "generate_linkedin_outreach_v1": "xhigh",
        }
        for task, expected in scopes.items():
            with self.subTest(task=task):
                effort=AIP.current_reasoning_effort(task)
                self.assertEqual(effort, expected)
                args=AIP._codex_reasoning_args(effort)
                self.assertEqual(args, ["-c", "model_reasoning_effort="+json.dumps(expected)])
                self.assertEqual(args.count("-c"),1)
        # Unset effort inherits Codex; command contains no duplicate override.
        self.assertEqual(AIP._codex_reasoning_args(None),[])

    def test_real_codex_request_path_uses_exactly_same_effort_as_receipt_key(self):
        # The full production request builder is exercised, but subprocess
        # and persistence are mocked so no billable API call or real prospect
        # state can ever be touched by this test.
        AIP.save_provider_settings(
            model="gpt-6.1-sol",default_reasoning_effort="low",
            initial_outreach_reasoning_effort="xhigh",
        )
        receipt_efforts=[]
        commands=[]
        def digest(**kwargs):
            receipt_efforts.append(kwargs["effort"])
            return "f" * 64
        def run(args,**kwargs):
            commands.append(list(args))
            out=Path(args[args.index("-o")+1])
            out.write_text('{"test_ok":true}',encoding="utf-8")
            return SimpleNamespace(returncode=0,stderr="")
        receipt_dir=Path(self.tmp.name)/"mock-receipt"
        receipt_dir.mkdir()
        with (
            patch.object(AIP,"MODE","codex"),
            patch.object(AIP,"CODEX_BIN","/absent/codex-binary"),
            patch.object(AIP,"CODEX_CWD",self.tmp.name),
            patch.object(AIP,"resolve_codex_bin",return_value=sys.executable),
            patch.object(AIP.EFFICIENCY,"circuit_state",return_value={"paused":False}),
            patch.object(AIP.PUP,"require_task"),
            patch.object(AIP,"_require_customer_copy_policy"),
            patch.object(AIP,"skill_route",return_value={"skill_display":[]}),
            patch.object(AIP,"_load_routed_skills",return_value=("",[])),
            patch.object(AIP,"_provider_audit_meta",return_value={"audit_id":"fake"}),
            patch.object(AIP,"_finish_provider_audit",side_effect=lambda data,*a,**k:data),
            patch.object(AIP,"_codex_schema",return_value={
                "type":"object","properties":{"test_ok":{"type":"boolean"}},
                "required":["test_ok"],"additionalProperties":False
            }),
            patch.object(AIP,"_task_cli_args",return_value=[]),
            patch.object(AIP.RECEIPTS,"digest_request",side_effect=digest),
            patch.object(AIP.RECEIPTS,"reserve",return_value=(receipt_dir,None,"new")),
            patch.object(AIP.RECEIPTS,"commit"),
            patch.object(AIP.subprocess,"run",side_effect=run),
        ):
            for task in ("classify_prospect_relevance_v1",
                         "generate_initial_outreach_v1",
                         "generate_linkedin_outreach_v1"):
                result=AIP._codex_request(task,"mock-version",{})
                self.assertEqual(result,{"test_ok":True})
        self.assertEqual(receipt_efforts,["low","xhigh","xhigh"])
        self.assertEqual(len(commands),3)
        for command,effort in zip(commands,receipt_efforts):
            self.assertEqual(command.count("-c"),1)
            self.assertIn('model_reasoning_effort='+json.dumps(effort),command)
            self.assertEqual(command[command.index("--model")+1],"gpt-6.1-sol")
            self.assertNotIn("timeout",command)

    def test_api_save_persists_both_efforts_and_rejects_invalid_without_db_mutation(self):
        import router_email as RE
        fake_db=Mock()
        with (
            patch.object(RE,"get_conn",return_value=fake_db),
            patch.object(RE.SV,"log_change") as audit,
        ):
            response=RE.save_email_ai_provider_settings(
                RE.EmailAIProviderSettingsIn(
                    model="gpt-6.1-sol",
                    default_reasoning_effort="medium",
                    initial_outreach_reasoning_effort="high",
                )
            )
            self.assertTrue(response["ok"])
            self.assertEqual(response["provider"]["default_reasoning_effort"],"medium")
            self.assertEqual(response["settings"]["initial_outreach_reasoning_effort"],"high")
            self.assertEqual(audit.call_count,3)  # model plus both efforts
            fake_db.commit.assert_called_once()
            before=AIP.RUNTIME_SETTINGS_PATH.read_bytes()
            with self.assertRaisesRegex(Exception,"400"):
                RE.save_email_ai_provider_settings(
                    RE.EmailAIProviderSettingsIn(
                        model="gpt-6-sol",
                        default_reasoning_effort="invalid",
                        initial_outreach_reasoning_effort="xhigh",
                    )
                )
            self.assertEqual(AIP.RUNTIME_SETTINGS_PATH.read_bytes(),before)
            self.assertEqual(audit.call_count,3)

    def test_connectivity_test_uses_candidate_model_without_saving(self):
        AIP.save_provider_model("gpt-6-sol")

        def fake_run(args, **kwargs):
            self.assertIn("--model", args)
            self.assertEqual(args[args.index("--model") + 1], "gpt-6.1-sol")
            self.assertNotIn("timeout", kwargs)
            out_path = Path(args[args.index("-o") + 1])
            out_path.write_text("MODEL_OK\n", encoding="utf-8")
            return SimpleNamespace(returncode=0, stderr="")

        with patch.object(AIP, "resolve_codex_bin", return_value="/tmp/fake-codex"), \
             patch.object(AIP.subprocess, "run", side_effect=fake_run):
            out = AIP.test_connectivity("gpt-6.1-sol", timeout_seconds=15)
        self.assertTrue(out["ok"])
        self.assertEqual(out["kind"], "ok")
        self.assertEqual(AIP.current_model(), "gpt-6-sol")

    def test_connectivity_error_kinds_are_distinct(self):
        self.assertEqual(AIP._connectivity_error_kind("model not found"), "model_not_found")
        self.assertEqual(AIP._connectivity_error_kind("not available for this account"), "model_access_denied")
        self.assertEqual(AIP._connectivity_error_kind("Selected model is at capacity"), "capacity")

    def test_provider_status_declares_no_hard_timeout(self):
        status = AIP.provider_status()
        self.assertFalse(status["hard_timeout_enabled"])
        self.assertEqual(status["timeout_policy"], "no_hard_timeout")
        self.assertIsNone(status["reply_analysis_timeout_seconds"])
        self.assertIsNone(status["initial_outreach_timeout_seconds"])
        self.assertIsNone(status["prospect_triage_timeout_seconds"])

    def test_customer_facing_tasks_require_foreign_trade_copy_policy(self):
        with self.assertRaisesRegex(
            AIP.EmailAIError, "customer_copy_policy is missing"
        ):
            AIP._require_customer_copy_policy(
                "generate_customer_followup_v1",
                {"luoke_business_context": {}},
            )
        AIP._require_customer_copy_policy(
            "generate_customer_followup_v1",
            {
                "luoke_business_context": {
                    "customer_copy_policy": {"mandatory": True}
                }
            },
        )
        AIP._require_customer_copy_policy(
            "classify_prospect_relevance_v1",
            {"luoke_business_context": {}},
        )

    def test_ui_and_api_contract_are_exposed(self):
        root = Path(__file__).parent.parent
        web = (root / "web" / "app.js").read_text(encoding="utf-8")
        index = (root / "web" / "index.html").read_text(encoding="utf-8")
        router = (Path(__file__).parent / "router_email.py").read_text(encoding="utf-8")
        self.assertIn('data-tool="ai-provider"', index)
        self.assertIn('/app.js?v=', index)
        # Shared original screen now suppresses immediate-send for personal
        # mailboxes even when approved; the historical condition lacked this
        # safety requirement and must not be restored for a static test.
        self.assertIn('approved && !personal && !plannedExpired && !aq04Pilot ? `<button class="mini primary" data-approval-send=', web)
        self.assertNotIn('approved && !m.send_at_beijing ? `<button class="mini primary" data-approval-send=', web)
        self.assertIn("无硬超时", web)
        self.assertIn("loadToolAIProvider", web)
        self.assertIn('id="providerDefaultEffort"', web)
        self.assertIn('id="providerOutreachEffort"', web)
        self.assertIn('default_reasoning_effort: normal', web)
        self.assertIn('initial_outreach_reasoning_effort: outreach', web)
        self.assertIn('reasoning_effort: Optional[str]', router)
        self.assertIn("/api/email-ai/provider-test", web)
        self.assertIn("/api/email-ai/provider-settings", web)
        self.assertIn("最近 Provider Skill 审计", web)
        self.assertIn("provider_call_audits", web)
        self.assertIn("本次 Skills：", web)
        self.assertIn('@router.post("/email-ai/provider-test")', router)
        self.assertIn('@router.post("/email-ai/provider-settings")', router)
        self.assertIn('out.pop("provider_call_audits", None)', router)


if __name__ == "__main__":
    unittest.main()
