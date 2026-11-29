import json
import unittest
from dataclasses import replace
from unittest.mock import Mock

from agent_contracts import Capability, Mode, TASK_TOOLS, ToolResult
from agent_provider_adapter import (
    ECHO, FINAL, FUNCTION, STRUCTURED_SCHEMA, STRUCTURED_OBJECT, STRUCTURED_DIRECT, MAX_RESPONSE,
    MockProbeRunner, ProtocolAdapter, ProtocolError, TransportFailure,
    bind_route, strict_json, validate_value,
)
from email_ai_provider import _codex_schema
from test_model_independent_provider_chain import fixture


def route(protocol=FUNCTION, **kw):
    fields = dict(profile_id="synthetic-profile",model="synthetic-model",
                  base_url="https://example.test/v1",protocol=protocol)
    return bind_route(**{**fields,**kw})


def envelope(message, reason="stop", model="synthetic-model", usage=True):
    data = {"model":model,"choices":[{"message":{"role":"assistant",**message},
                                    "finish_reason":reason}]}
    if usage:
        data["usage"] = {"prompt_tokens":11,"completion_tokens":7,"total_tokens":18}
    return json.dumps(data)


def tool(id,slot,name="echo_token",args=None):
    return {"type":"function","id":id,"function":{
        "name":name,"arguments":json.dumps({"slot":slot}) if args is None else args}}


def emit_calls(protocol,calls):
    if protocol == FUNCTION:
        return envelope({"content":None,"tool_calls":calls},"tool_calls")
    if protocol == STRUCTURED_DIRECT:
        return envelope({"content":json.dumps({"action":"tool_requests",
            "tool_requests":[{"id":c["id"],"name":c["function"]["name"],
                              "arguments":strict_json(c["function"]["arguments"])} for c in calls],
            "final_result":None})})
    return envelope({"content":json.dumps({"action":"tool_requests",
        "tool_requests":[{"id":c["id"],"name":c["function"]["name"],
                         "arguments_json":c["function"]["arguments"]} for c in calls],
        "final_json":""})})


def emit_final(protocol,value,usage=True):
    content = json.dumps(value)
    if protocol == STRUCTURED_DIRECT:
        content=json.dumps({"action":"final","tool_requests":[],"final_result":value})
    elif protocol != FUNCTION:
        content = json.dumps({"action":"final","tool_requests":[],"final_json":content})
    return envelope({"content":content},usage=usage)


class EchoMock:
    """Consume returned tool messages, not challenge values from test internals."""
    def __init__(self, protocol):
        self.protocol = protocol
        self.requests = []
        self.tokens = {}
    def __call__(self,payload):
        self.requests.append(payload)
        self.assert_payload(payload)
        n = len(self.requests)
        for msg in payload["messages"]:
            if self.protocol == FUNCTION and msg["role"] == "tool":
                id = msg["tool_call_id"]
                result = json.loads(msg["content"])
            elif self.protocol != FUNCTION and msg["role"] == "user":
                try: item = json.loads(msg["content"])
                except ValueError: continue
                if item.get("type") != "tool_result": continue
                id = item["tool_call_id"]
                result = item["result"]
            else:
                continue
            self.tokens[id] = result["data"]["token"]
        if n == 1:
            assert self.tokens == {}
            return emit_calls(self.protocol,[tool("a-id","a"),tool("b-id","b")])
        if n == 2:
            assert set(self.tokens)=={"a-id","b-id"}
            return emit_calls(self.protocol,[tool("c-id","c")])
        assert n==3 and set(self.tokens)=={"a-id","b-id","c-id"}
        return emit_final(self.protocol,{"tokens":[self.tokens[k] for k in ("a-id","b-id","c-id")]})
    def assert_payload(self,payload):
        assert payload["model"]=="synthetic-model" and payload["stream"] is False
        if self.protocol==FUNCTION:
            assert payload["tools"][0]["function"]["name"]=="echo_token"
            assert payload["tool_choice"]=="auto"
        elif self.protocol in (STRUCTURED_SCHEMA,STRUCTURED_DIRECT):
            fmt=payload["response_format"]
            assert fmt["type"]=="json_schema" and fmt["json_schema"]["strict"] is True
            assert "action" in fmt["json_schema"]["schema"]["properties"]
            assert "tools" not in payload
        else:
            assert payload["response_format"]=={"type":"json_object"}
            assert "tools" not in payload


class AdapterTests(unittest.TestCase):
    def adapter(self,protocol=FUNCTION):
        return ProtocolAdapter(route(protocol),[ECHO],FINAL)

    def test_multiround_multi_tool_all_protocols(self):
        for protocol in (FUNCTION,STRUCTURED_SCHEMA,STRUCTURED_OBJECT,STRUCTURED_DIRECT):
            with self.subTest(protocol=protocol):
                mock=EchoMock(protocol)
                runner=MockProbeRunner(mock_transport=mock,isolated_test_enabled=True)
                result=runner.run(route(protocol))
                self.assertEqual(result.capability,Capability.SUPPORTED,result.reason)
                self.assertEqual(result.request_count,3)
                self.assertEqual(result.tool_count,3)
                self.assertEqual(sum(u["total_tokens"] for u in result.usage_by_round),54)
                self.assertEqual(result.reported_models,("synthetic-model",)*3)
                self.assertEqual(result.evidence_kind,"mock")
                self.assertTrue(result.admitted(route(protocol),isolated_test=True))
                self.assertFalse(result.admitted(route(protocol)))
                self.assertEqual(len(runner.reports),1)
                self.assertEqual(len(mock.requests),3)
                with self.assertRaisesRegex(ProtocolError,"probe_attempt_limit"):
                    runner.run(route(protocol))
                self.assertEqual(len(mock.requests),3)

    def test_probe_disabled_and_binding_invalidation(self):
        mock=Mock()
        with self.assertRaisesRegex(ProtocolError,"probe_disabled"):
            MockProbeRunner(mock_transport=mock).run(route())
        mock.assert_not_called()
        report=MockProbeRunner(mock_transport=EchoMock(FUNCTION),isolated_test_enabled=True).run(route())
        self.assertTrue(report.matches(route()))
        for changed in (route(model="new"),route(profile_id="new"),
                        route(base_url="https://example.test/v2"),route(STRUCTURED_SCHEMA),
                        route(STRUCTURED_OBJECT)):
            self.assertFalse(report.matches(changed))
            self.assertFalse(report.admitted(changed,isolated_test=True))
        self.assertEqual(route().capability,Capability.UNKNOWN)
        self.assertEqual(route(base_url="https://example.test/v1/"),route())
        with self.assertRaises(ValueError):
            route(base_url="https://user:pass@example.test/v1")

    def test_pending_ids_and_exact_tool_result_binding(self):
        for protocol in (FUNCTION,STRUCTURED_SCHEMA):
            adapter=self.adapter(protocol)
            turn=adapter.decode(emit_calls(protocol,[tool("x","a"),tool("y","b")]))
            self.assertEqual([c.call_id for c in turn.calls],["x","y"])
            with self.assertRaisesRegex(ProtocolError,"tool_results_pending"):
                adapter.payload([])
            with self.assertRaisesRegex(ProtocolError,"tool_result_id_mismatch"):
                adapter.append_results([],turn,[ToolResult("y","ok",{})])
            messages=adapter.append_results([],turn,[ToolResult("x","ok",{}),ToolResult("y","ok",{})])
            self.assertEqual(len(messages),3)
            with self.assertRaisesRegex(ProtocolError,"invalid_or_duplicate_call_id"):
                adapter.decode(emit_calls(protocol,[tool("x","c")]))

    def test_same_turn_duplicates_unknown_tools_bad_args(self):
        for protocol in (FUNCTION,STRUCTURED_SCHEMA):
            for calls,code in (
                ([tool("x","a"),tool("x","b")],"invalid_or_duplicate_call_id"),
                ([tool("x","a",name="send_email")],"unknown_tool"),
                ([tool("x","z")],"schema_enum_mismatch"),
                ([tool("x","a",args='{"slot":"a","slot":"b"}')],"duplicate_json_key"),
                ([tool("x","a",args='{"slot":"a","extra":1}')],"schema_extra_fields"),
                ([tool("x","a",args='not json')],"invalid_json")):
                with self.subTest(protocol=protocol,code=code):
                    adapter=self.adapter(protocol)
                    with self.assertRaisesRegex(ProtocolError,code):
                        adapter.decode(emit_calls(protocol,calls))
                    self.assertEqual(adapter.seen_ids,set())
                    self.assertFalse(adapter.pending)

    def test_reject_mixed_actions_nonjson_and_truncated(self):
        for data in (
            envelope({"content":"I think final is fine"}),
            envelope({"content":"{}"},"length"),
            envelope({"content":"{}","tool_calls":[tool("x","a")]}),
            envelope({"content":"{}","tool_calls":[tool("x","a")]},"tool_calls"),
            envelope({"content":"{}","refusal":"denied"}),
            envelope({"content":"{}"},"content_filter"),
            envelope({"content":None,"function_call":{"name":"echo_token"}}),
            envelope({"content":"{}"},model="different-model"),
            '{"choices":[]}',
            '{"error":{"message":"vendor secret"}}',
            "x"*(MAX_RESPONSE+1),
        ):
            with self.subTest(data=data[:90]):
                with self.assertRaises(ProtocolError):
                    self.adapter().decode(data)
        for obj in (
            {"action":"final","tool_requests":[{"id":"x","name":"echo_token","arguments_json":"{}"}],"final_json":"{}"},
            {"action":"tool_requests","tool_requests":[],"final_json":"{}"},
            {"action":"final","tool_requests":[],"final_json":""},
            {"action":"final","tool_requests":[],"final_json":"{}","extra":True},
        ):
            with self.assertRaises(ProtocolError):
                self.adapter(STRUCTURED_SCHEMA).decode(envelope({"content":json.dumps(obj)}))

    def test_usage_unknown_and_malformed(self):
        value={"tokens":["a","b","c"]}
        self.assertIsNone(self.adapter().decode(emit_final(FUNCTION,value,False)).usage)
        data=json.loads(emit_final(FUNCTION,value))
        for bad in ({"prompt_tokens":True},{"total_tokens":-1},
                    {"prompt_tokens":1,"completion_tokens":1,"total_tokens":5}):
            data["usage"]=bad
            with self.assertRaises(ProtocolError):
                self.adapter().decode(json.dumps(data))

    def test_real_task_schema_roundtrip_no_business_changes(self):
        for task in sorted(TASK_TOOLS):
            schema=_codex_schema(task)
            value=fixture(schema)
            for protocol in (FUNCTION,STRUCTURED_SCHEMA,STRUCTURED_OBJECT,STRUCTURED_DIRECT):
                with self.subTest(task=task,protocol=protocol):
                    adapter=ProtocolAdapter(route(protocol),[],schema)
                    self.assertEqual(adapter.decode(emit_final(protocol,value)).final,value)

    def test_direct_schema_embeds_business_and_arguments_and_rejects_mixed_actions(self):
        adapter=self.adapter(STRUCTURED_DIRECT)
        schema=adapter.payload([])["response_format"]["json_schema"]["schema"]
        self.assertEqual(schema["properties"]["final_result"]["anyOf"],[FINAL,{"type":"null"}])
        self.assertEqual(schema["properties"]["tool_requests"]["items"]["properties"]["arguments"]["anyOf"],[ECHO.parameters])
        self.assertNotIn("final_json",schema["properties"])
        good={"action":"final","tool_requests":[],"final_result":{"tokens":["a","b","c"]}}
        call={"id":"x","name":"echo_token","arguments":{"slot":"a"}}
        invalid=[
            {**good,"final_result":json.dumps(good["final_result"])},
            {**good,"tool_requests":[call]},
            {**good,"final_result":None},
            {**good,"final_result":{"tokens":["a","b","c"],"extra":True}},
            {**good,"extra":True},
            {"action":"tool_requests","tool_requests":[call],"final_result":{}},
            {"action":"tool_requests","tool_requests":[],"final_result":None},
            {"action":"tool_requests","tool_requests":[{**call,"arguments":"{}"}],"final_result":None},
            {"action":"tool_requests","tool_requests":[{**call,"arguments":{"slot":"z"}}],"final_result":None},
            {"action":"tool_requests","tool_requests":[{**call,"name":"send_email"}],"final_result":None},
            {"action":"tool_requests","tool_requests":[call,call],"final_result":None},
        ]
        for obj in invalid:
            with self.assertRaises(ProtocolError):
                adapter.decode(envelope({"content":json.dumps(obj)}))
            self.assertEqual(adapter.seen_ids,set())
        duplicate='{"action":"final","tool_requests":[],"final_result":{"tokens":["a","b","c"],"tokens":["x","y","z"]}}'
        with self.assertRaisesRegex(ProtocolError,"duplicate_json_key"):
            adapter.decode(envelope({"content":duplicate}))
        self.assertEqual(adapter.decode(envelope({"content":json.dumps(good)})).final,good["final_result"])
        with self.assertRaises(ProtocolError):
            self.adapter(STRUCTURED_SCHEMA).decode(emit_final(STRUCTURED_DIRECT,good["final_result"]))

    def test_strict_json_and_schema_types(self):
        for text in ('{"a":1,"a":2}','{"a":NaN}','{"a":Infinity}','```json\n{}\n```'):
            with self.assertRaises(ProtocolError):
                strict_json(text)
        for value,schema in ((True,{"type":"integer"}),(1.5,{"type":"integer"}),
                             (1,{"type":"boolean"}),(float("inf"),{"type":"number"}),
                             ("x",{"type":"string","pattern":"z"}),
                             ([1,2],{"type":"array","items":{"type":"integer"},"maxItems":1})):
            with self.assertRaises(ProtocolError):
                validate_value(value,schema)

    def test_transport_failures_no_retry_and_no_activation(self):
        for kind in ("unsupported","rate_limit","quota_refused","refused","timeout","uncertain","preflight"):
            with self.subTest(kind=kind):
                mock=Mock(side_effect=TransportFailure(kind))
                runner=MockProbeRunner(mock_transport=mock,isolated_test_enabled=True)
                report=runner.run(route())
                self.assertEqual(report.reason,kind)
                self.assertEqual(report.capability,Capability.UNSUPPORTED if kind=="unsupported" else Capability.DEGRADED)
                self.assertEqual(report.usage_by_round,(None,))
                self.assertFalse(report.admitted(route(),isolated_test=True))
                mock.assert_called_once()
        for failure in (TimeoutError(),OSError("secret"),):
            mock=Mock(side_effect=failure)
            report=MockProbeRunner(mock_transport=mock,isolated_test_enabled=True).run(route())
            self.assertEqual(report.capability,Capability.DEGRADED)
            self.assertNotIn("secret",report.reason)
            mock.assert_called_once()

    def test_model_ok_not_a_probe_and_guessed_tokens_fail(self):
        mock=Mock(return_value=envelope({"content":"MODEL_OK"}))
        result=MockProbeRunner(mock_transport=mock,isolated_test_enabled=True).run(route())
        self.assertEqual(result.capability,Capability.DEGRADED)
        mock.assert_called_once()
        mock=Mock(side_effect=[emit_calls(FUNCTION,[tool("a","a"),tool("b","b")]),
                                emit_calls(FUNCTION,[tool("c","c")]),
                                emit_final(FUNCTION,{"tokens":["guess"]*3})])
        result=MockProbeRunner(mock_transport=mock,isolated_test_enabled=True).run(route())
        self.assertEqual(result.reason,"challenge_not_proven")
        self.assertEqual(result.capability,Capability.DEGRADED)
        self.assertEqual(mock.call_count,3)

    def test_missing_or_extra_tools_stop_probe(self):
        for calls in ([tool("a","a")],[tool("a","a"),tool("b","b"),tool("c","c")],
                      [tool("a","a"),tool("b","a")]):
            mock=Mock(return_value=emit_calls(FUNCTION,calls))
            report=MockProbeRunner(mock_transport=mock,isolated_test_enabled=True).run(route())
            self.assertEqual(report.reason,"probe_tool_sequence_mismatch")
            mock.assert_called_once()
