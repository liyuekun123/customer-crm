import unittest
from dataclasses import replace
from unittest.mock import Mock
import email_ai_provider as provider
from agent_contracts import AgentContractError, Capability, Mode, Status, TASK_TOOLS
from agent_runtime import AgentRuntime, AdapterResponse
from test_agent_contracts import request, ROUTE, NOW
from test_model_independent_provider_chain import fixture

class AgentRuntimeTests(unittest.TestCase):
    def runtime(self, adapter):
        return AgentRuntime(adapter=adapter, isolated_test_enabled=True, clock=lambda: NOW)

    def test_all_current_task_schemas_roundtrip(self):
        for task in sorted(TASK_TOOLS):
            with self.subTest(task=task):
                schema = provider._codex_schema(task)
                original = fixture(schema)
                adapter = Mock(return_value=AdapterResponse(original, ROUTE, "synthetic-receipt", {"calls":1}))
                req = request(task_name=task, business_schema=schema)
                result = self.runtime(adapter).run(req)
                self.assertEqual(result.status, Status.COMPLETED)
                self.assertEqual(result.as_business_result(), original)
                self.assertEqual(result.receipt_id, "synthetic-receipt")
                self.assertEqual(result.provider_actual, ROUTE)
                adapter.assert_called_once_with(req)

    def test_disabled_unknown_and_expired_never_call(self):
        adapter = Mock()
        self.assertEqual(AgentRuntime(adapter=adapter).run(request()).error_code, "runtime_disabled")
        self.assertEqual(self.runtime(adapter).run(request(provider_route=replace(ROUTE, capability=Capability.UNKNOWN))).error_code,
                         "capability_not_verified")
        self.assertEqual(self.runtime(adapter).run(request(deadline=NOW)).status, Status.BUDGET_EXHAUSTED)
        adapter.assert_not_called()

    def test_uncertain_no_retry(self):
        adapter = Mock(side_effect=TimeoutError)
        result = self.runtime(adapter).run(request())
        self.assertEqual(result.status, Status.RESULT_UNCERTAIN)
        adapter.assert_called_once()
        with self.assertRaises(AgentContractError):
            result.as_business_result()

    def test_transport_neutral_mock_and_snapshot_mismatch(self):
        for mode in Mode:
            route = replace(ROUTE, mode=mode)
            req = request(provider_route=route, allowed_tools=set())
            adapter = Mock(return_value=AdapterResponse({"summary":"synthetic"}, route))
            self.assertEqual(self.runtime(adapter).run(req).provider_actual, route)
            adapter.assert_called_once_with(req)
        adapter = Mock()
        corrupted = replace(request(), input_snapshot_hash="incorrect")
        self.assertEqual(self.runtime(adapter).run(corrupted).error_code, "snapshot_mismatch")
        adapter.assert_not_called()

    def test_invalid_schema_and_provider_mismatch(self):
        adapter = Mock(return_value=AdapterResponse({}, ROUTE))
        self.assertEqual(self.runtime(adapter).run(request()).error_code, "invalid_business_result")
        adapter.return_value = AdapterResponse({"summary":"synthetic"}, replace(ROUTE, model="wrong-model"))
        self.assertEqual(self.runtime(adapter).run(request()).error_code, "provider_binding_mismatch")
