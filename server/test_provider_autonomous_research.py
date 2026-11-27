"""Isolated contract tests: no real customer, network or billable model call."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import email_ai_provider as AIP
import provider_research_policy as POLICY
import provider_result_receipt as RECEIPTS


def example(rule):
    if "enum" in rule:
        return rule["enum"][0]
    return {"object": lambda: {k: example(v) for k, v in rule["properties"].items()},
            "array": lambda: [], "string": lambda: "synthetic",
            "number": lambda: 0.9}[rule["type"]]()


class AutonomousResearchTests(unittest.TestCase):
    def test_writing_can_research_but_classification_stays_tool_free(self):
        for task in POLICY.WRITING_TASKS:
            args = AIP._task_cli_args(task)
            self.assertIn('web_search="live"', args)
            self.assertIn("--enable", args)
            self.assertEqual(args[args.index("--enable") + 1], "shell_tool")
            self.assertNotIn('web_search="disabled"', args)
            self.assertNotIn("danger-full-access", args)
            self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", args)
            self.assertIn("research", AIP._codex_schema(task)["required"])
        for task in ("classify_inbound_inquiry_v1", "classify_prospect_relevance_v1",
                     "extract_bounce_replacement_contacts_v1"):
            self.assertIn('web_search="disabled"', AIP._task_cli_args(task))
            self.assertNotIn("--enable", AIP._task_cli_args(task))
            self.assertNotIn("research", AIP._codex_schema(task)["properties"])

    def test_actual_request_exposes_tools_preserves_sandbox_and_audits_research(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            receipt = root / "receipt"
            receipt.mkdir()
            task = "generate_initial_outreach_v1"
            result = example(AIP._codex_schema(task))
            result["research"]["sources"] = [{
                "url": "https://synthetic.example/products", "title": "Products",
                "excerpt": "Cable compounds", "finding": "Cable application"}]
            commands = []
            audits = []

            def run(args, **kwargs):
                commands.append(args)
                self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
                self.assertIn("--json", args)
                self.assertIn('web_search="live"', args)
                self.assertIn("--enable", args)
                self.assertNotIn("timeout", kwargs)
                self.assertEqual(args[-1], "-")
                self.assertIn("CRM is background/reference", kwargs["input"])
                self.assertIn("Do not modify files or databases", kwargs["input"])
                self.assertIn("body need NOT contain", kwargs["input"])
                self.assertIn("OWNER SALES WRITING POLICY", kwargs["input"])
                self.assertIn("no mandatory opening, product count", kwargs["input"])
                self.assertIn("Existing quotes, sample commitments", kwargs["input"])
                Path(args[args.index("-o") + 1]).write_text(json.dumps(result))
                kwargs["stdout"].write(json.dumps({"type": "item.completed", "item": {
                    "id": "web_1", "type": "web_search", "query": "synthetic public website"}}) + "\n")
                return SimpleNamespace(returncode=0, stderr="")

            with (
                patch.object(AIP, "MODE", "codex"),
                patch.object(AIP, "CODEX_CWD", td),
                patch.object(AIP, "RUNTIME_SETTINGS_PATH", root / "settings.json"),
                patch.object(AIP, "resolve_codex_bin", return_value=sys.executable),
                patch.object(AIP, "require_provider_enabled"),
                patch.object(AIP, "_require_customer_copy_policy"),
                patch.object(AIP, "_load_routed_skills", return_value=("test skill", [])),
                patch.object(AIP, "current_model", return_value="synthetic-model"),
                patch.object(AIP, "current_reasoning_effort", return_value="medium"),
                patch.object(AIP.EFFICIENCY, "circuit_state", return_value={"paused": False}),
                patch.object(AIP.RECEIPTS, "reserve", return_value=(receipt, None, "new")),
                patch.object(AIP.RECEIPTS, "commit") as commit,
                patch.object(AIP, "_persist_provider_call_audit",
                             side_effect=lambda meta, **kw: audits.append(meta) or True),
                patch.object(AIP.subprocess, "run", side_effect=run),
            ):
                out = AIP._codex_request(task, "synthetic-version", {
                    "customer": {"id": "CUS-SYNTHETIC"},
                    "official_application_terms": ["old irrelevant application"]})
            self.assertEqual(len(commands), 1)
            commit.assert_called_once()
            self.assertEqual(out["_provider_audit"]["research_activity"]["web_calls"], 1)
            self.assertEqual(audits[-1]["skill_routing"]["research_summary"]["source_count"], 1)
            self.assertNotIn("research", audits[-1]["skill_routing"])
            self.assertEqual(out["_provider_audit"]["research"], result["research"])
            self.assertIn("writing_decision", out["_provider_audit"]["research"])
            self.assertEqual(audits[-1]["skill_routing"]["research_evidence_status"],
                             "model_reported_for_review")
            self.assertEqual((receipt / "tool_events.jsonl").stat().st_mode & 0o777, 0o600)

    def test_real_cli_quota_event_wins_over_misleading_stdin_banner(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            receipt=root/"receipt"
            receipt.mkdir()
            # The mocked reserve below must create the same durable state as
            # the real reservation before testing an upstream quota refusal.
            (receipt/"state.json").write_text(json.dumps({"status":"running","key":receipt.name,"created_at":"2026-11-25T00:00:00+00:00"}))
            task="generate_initial_outreach_v1"
            def failed_run(args,**kwargs):
                self.assertIn("--json",args)
                self.assertIn('web_search="live"',args)
                kwargs["stdout"].write(json.dumps({
                    "type":"thread.started","thread_id":"synthetic"})+"\n")
                kwargs["stdout"].write(json.dumps({"type":"error",
                    "message":"You've hit your usage limit; try again at 10:46 AM."})+"\n")
                kwargs["stdout"].write(json.dumps({"type":"turn.failed",
                    "error":{"message":"You've hit your usage limit; "
                                        "try again at 10:46 AM."}})+"\n")
                return SimpleNamespace(returncode=1,
                                       stderr="Reading additional input from stdin...")
            with (
                patch.object(AIP,"MODE","codex"),
                patch.object(AIP,"CODEX_CWD",td),
                patch.object(AIP,"RUNTIME_SETTINGS_PATH",root/"settings.json"),
                patch.object(AIP,"resolve_codex_bin",return_value=sys.executable),
                patch.object(AIP,"require_provider_enabled"),
                patch.object(AIP,"_require_customer_copy_policy"),
                patch.object(AIP,"_load_routed_skills",return_value=("",[])),
                patch.object(AIP,"current_model",return_value="synthetic"),
                patch.object(AIP,"current_reasoning_effort",return_value="medium"),
                patch.object(AIP.EFFICIENCY,"circuit_state",return_value={"paused":False}),
                patch.object(AIP.EFFICIENCY,"trip") as quota_trip,
                patch.object(AIP.RECEIPTS,"reserve",return_value=(receipt,None,"new")),
                patch.object(AIP,"_persist_provider_call_audit",return_value=True),
                patch.object(AIP.subprocess,"run",side_effect=failed_run),
            ):
                with self.assertRaises(AIP.EmailAIError) as raised:
                    AIP._codex_request(task,"synthetic-version",{
                        "customer":{"id":"CUS-FAKE"}})
            self.assertIn("usage limit",str(raised.exception))
            self.assertNotIn("Reading additional input",str(raised.exception))
            quota_trip.assert_called_once()
            self.assertEqual(POLICY.activity(receipt/"tool_events.jsonl")["web_calls"],0)
            self.assertEqual(POLICY.terminal_failure(
                receipt/"tool_events.jsonl")["kind"],"usage_limit")

    def test_provider_event_failure_requires_final_failed_turn(self):
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/"events.jsonl"
            usage="You've hit your usage limit. Try again at 10:46 AM."
            path.write_text("\n".join(json.dumps(event) for event in [
                {"type":"error","message":usage},
                {"type":"turn.completed"},
            ]))
            self.assertIsNone(POLICY.terminal_failure(path))
            path.write_text("\n".join(json.dumps(event) for event in [
                {"type":"error","message":"generic timeout"},
                {"type":"turn.failed","error":{"message":"network timeout"}},
            ]))
            self.assertIsNone(POLICY.terminal_failure(path))

    def test_missing_source_report_does_not_silently_pass_new_output_schema(self):
        schema = AIP._codex_schema("generate_customer_followup_v1")
        data = example(schema)
        RECEIPTS._validate(data, schema)
        del data["research"]
        with self.assertRaises(ValueError):
            RECEIPTS._validate(data, schema)

    def test_tool_activity_does_not_treat_model_text_as_a_web_call(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "events.jsonl"
            rows = [
                {"type": "item.completed", "item": {"type": "agent_message",
                    "id": "msg", "text": "I searched the web."}},
                {"type": "item.started", "item": {"type": "web_search", "id": "w"}},
                {"type": "item.completed", "item": {"type": "web_search", "id": "w"}},
                {"type": "item.completed", "item": {"type": "web_search", "id": "w"}},
                {"type": "item.completed", "item": {"type": "command_execution",
                    "id": "read", "aggregated_output": "private source"}},
            ]
            path.write_text("\n".join(json.dumps(r) for r in rows))
            activity = POLICY.activity(path)
            self.assertEqual(activity, {"status": "recorded", "web_calls": 1, "local_commands": 1})
            self.assertNotIn("private source", json.dumps(activity))
            self.assertEqual(POLICY.activity(Path(td) / "missing")["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
