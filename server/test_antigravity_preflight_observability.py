import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import acquisition_report_snapshots as SNAP
import antigravity_agent_transport as T
import antigravity_business_runtime as B
import antigravity_crm_route as ROUTE
import antigravity_crm_task as TASK
import antigravity_research_transport as RT
import email_ai_provider as A
import provider_profiles as P
from test_antigravity_crm_route import fixture


class AntigravityPreflightAndObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.settings = self.root / "settings.json"
        self.usage = {k: 1 for k in T.USAGE}
        self.semantic_task = "extract_bounce_replacement_contacts_v1"
        self.semantic_context = {
            "customer": {"id": "CUS-SYN", "name": "Synthetic Polymer", "domain": "example.org"},
            "bounce": {"recipient": "old@example.org", "reason": "550 user unknown"},
        }
        self.research_task = "discover_procurement_contacts_v1"
        self.research_context = {
            "public_company": {"name": "Synthetic Polymer", "domain": "example.org"},
        }
        p1 = patch.object(A, "RUNTIME_SETTINGS_PATH", self.settings)
        p2 = patch.object(A, "resolve_antigravity_bin", return_value="/usr/bin/true")
        p3 = patch.object(P, "native_activation_ready", return_value=True)
        p4 = patch.object(A, "require_provider_enabled", return_value=None)
        p5 = patch.object(B, "PREFLIGHT_RETRY_DELAY_SECONDS", 0.0)
        for p in (p1, p2, p3, p4, p5):
            p.start()
            self.addCleanup(p.stop)

    def test_init_timeout_default_is_45s(self):
        self.assertGreaterEqual(T.INIT_TIMEOUT_SECONDS, 45.0)

    def test_preflight_init_failure_retries_once_and_succeeds(self):
        prepared = TASK.prepare(self.semantic_task, "v-retry", self.semantic_context, model=P.NEON_MODEL)
        payload = fixture(prepared.schema)
        reply = T.AgentResult(payload, "conv-retry-ok", self.usage, 1.2, P.NEON_MODEL, stage_timings_ms={"cli_init_ms": 4200.0})
        calls = {"n": 0}

        def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise T.AgentError(
                    "agent_init_unavailable",
                    started=False,
                    stage_timings_ms={"cli_init_ms": 4100.0},
                    detail="exited_early rc=1 stderr=transient init",
                )
            return reply

        with patch.object(T, "run_assignment", side_effect=flaky):
            out, meta = B.execute_admitted(
                prepared,
                settings=self.settings,
                executable="/usr/bin/true",
                timeout_seconds=60,
            )
        self.assertEqual(calls["n"], 2)
        self.assertEqual(out, payload)
        self.assertEqual(meta["stage_timings_ms"]["transport"]["preflight_retries"], 1)
        self.assertEqual(meta["stage_timings_ms"]["transport"]["first_preflight_error"], "agent_init_unavailable")

    def test_preflight_failure_preserves_real_error_code_and_detail_in_audit(self):
        recorded = []

        def persist(meta, *, status, error=None):
            recorded.append((status, error, dict(meta.get("skill_routing") or {})))
            return True

        err = T.AgentError(
            "agent_init_unavailable",
            started=False,
            stage_timings_ms={"cli_init_ms": 45100.0},
            detail="timeout_after=45.0s stderr=slow startup",
        )
        with patch.object(A, "_persist_provider_call_audit", side_effect=persist), \
             patch.object(RT, "run_isolated", side_effect=err) as run:
            with self.assertRaises(A.ProviderQuotaError):
                ROUTE.invoke(self.research_task, "v-obs", self.research_context, P.NEON_PROFILE)
        # Retried once on retryable started=False preflight error
        self.assertEqual(run.call_count, 2)
        final = recorded[-1]
        status, error, routing = final
        self.assertEqual(status, "quota_paused")
        self.assertIn("preflight:agent_init_unavailable", error)
        self.assertIn("timeout_after=45.0s", error)
        self.assertEqual(routing.get("native_error_code"), "agent_init_unavailable")
        self.assertIn("slow startup", routing.get("native_error_detail", ""))

    def test_uncertain_failure_preserves_detail_in_audit(self):
        recorded = []

        def persist(meta, *, status, error=None):
            recorded.append((status, error, dict(meta.get("skill_routing") or {})))
            return True

        err = T.AgentError(
            "research_failed_or_oversize",
            started=True,
            stage_timings_ms={"communicate_ms": 120000.0},
            detail="exit_code=1 stdout_bytes=512 stderr=upstream reset",
        )
        with patch.object(A, "_persist_provider_call_audit", side_effect=persist), \
             patch.object(RT, "run_isolated", side_effect=err) as run:
            with self.assertRaises(A.ProviderResultUncertain):
                ROUTE.invoke(self.research_task, "v-uncertain", self.research_context, P.NEON_PROFILE)
        # started=True must NEVER retry
        self.assertEqual(run.call_count, 1)
        status, error, routing = recorded[-1]
        self.assertEqual(status, "result_uncertain")
        self.assertIn("research_failed_or_oversize", error)
        self.assertIn("exit_code=1", error)
        self.assertIn("upstream reset", routing.get("native_error_detail", ""))

    def test_parse_research_attaches_exit_code_and_incomplete_details(self):
        scope = {"allowed_hosts": [], "search_queries": [], "max_searches": 0, "max_reads": 0}
        schema = {"type": "object", "properties": {}}
        with self.assertRaises(T.AgentError) as ctx:
            RT.parse_research("", 2, schema, P.NEON_MODEL, scope, [], [], [])
        self.assertEqual(ctx.exception.code, "research_failed_or_oversize")
        self.assertIn("exit_code=2", ctx.exception.detail or "")

    def test_snapshot_exponential_retry_backoff(self):
        self.assertEqual(SNAP._retry_delay_seconds({"consecutive_errors": 1}), 120)
        self.assertEqual(SNAP._retry_delay_seconds({"consecutive_errors": 2}), 240)
        self.assertEqual(SNAP._retry_delay_seconds({"consecutive_errors": 3}), 480)
        self.assertEqual(SNAP._retry_delay_seconds({"consecutive_errors": 10}), 3600)
        now = dt.datetime(2026, 12, 5, 12, 0, tzinfo=SNAP.TZ)
        old = {"last_error": "QueryCanceled", "consecutive_errors": 3, "attempt_epoch": now.timestamp()}
        self.assertFalse(SNAP._due(old, "cohort", {"worker": "w", "research": "r"}, now + dt.timedelta(seconds=300)))
        self.assertTrue(SNAP._due(old, "cohort", {"worker": "w", "research": "r"}, now + dt.timedelta(seconds=481)))


if __name__ == "__main__":
    unittest.main()
