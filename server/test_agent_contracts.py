import unittest
from datetime import datetime, timezone
from dataclasses import replace
from agent_contracts import (AgentRequest, AgentContractError, Budget, Capability,
                             Mode, ProviderRoute, TASK_TOOLS)

ROUTE = ProviderRoute("synthetic-profile", "synthetic-model", "synthetic-endpoint-hash",
                      "test-v1", Mode.FUNCTION, Capability.SUPPORTED)
NOW = datetime(2026, 11, 29, tzinfo=timezone.utc)
DEADLINE = datetime(2026, 11, 30, tzinfo=timezone.utc)
SCHEMA = {"type": "object", "required": ["summary"], "properties": {"summary": {"type": "string"}}}

def request(**overrides):
    task = overrides.get("task_name", "generate_initial_outreach_v1")
    fields = dict(task_name=task, task_id="TASK-SYN", owner_user_id="OWNER-SYN",
                  customer_id="CUS-SYN", context={"summary": "synthetic"},
                  business_schema=SCHEMA, prompt_version="p1", schema_version="s1",
                  allowed_tools=TASK_TOOLS[task], budget=Budget(1, 2, 1, 1, 30),
                  deadline=DEADLINE, provider_route=ROUTE)
    return AgentRequest.bind(**{**fields, **overrides})

class AgentContractTests(unittest.TestCase):
    def test_binding_stable_across_routes(self):
        a = request()
        self.assertEqual(a.logical_request_id, request(provider_route=replace(ROUTE, model="other")).logical_request_id)
        for changes in ({"owner_user_id":"OTHER"}, {"task_id":"OTHER"},
                        {"customer_id":"OTHER"}, {"context":{"summary":"changed"}},
                        {"schema_version":"s2"}, {"prompt_version":"p2"},
                        {"allowed_tools":set()}, {"policy_version":"p2"}):
            self.assertNotEqual(a.logical_request_id, request(**changes).logical_request_id)

    def test_snapshot_and_identity_bound(self):
        ctx = {"nested":{"value":1}, "owner_user_id":"untrusted"}
        a = request(context=ctx)
        ctx["nested"]["value"] = 2
        a.context["nested"]["value"] = 3
        self.assertEqual(a.context["nested"]["value"], 1)
        self.assertEqual(a.owner_user_id, "OWNER-SYN")

    def test_task_tool_permissions(self):
        with self.assertRaises(AgentContractError):
            request(allowed_tools={"smtp_send"})
        with self.assertRaises(AgentContractError):
            request(task_name="classify_inbound_inquiry_v1", allowed_tools={"web_search"})
        self.assertEqual(request(task_name="classify_prospect_relevance_v1").allowed_tools, frozenset())
        with self.assertRaises(AgentContractError):
            request(provider_route=replace(ROUTE, mode=Mode.SUPPLIED))

    def test_missing_binding_and_invalid_budget(self):
        with self.assertRaises(AgentContractError):
            request(owner_user_id="")
        with self.assertRaises(AgentContractError):
            request(customer_id=None)
        with self.assertRaises(AgentContractError):
            Budget(1, -1, 0, 0, 5)
        with self.assertRaises(AgentContractError):
            request(deadline=datetime(2026,11,29))
