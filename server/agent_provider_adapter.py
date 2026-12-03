"""AG-02 OpenAI-compatible protocol codec and isolated synthetic probe.

No HTTP transport, credentials, production registration or business tool execution.
The injected transport in this work package MUST be a mock. Later work packages
own real admission, durable receipts, authorization, and model/tool orchestration.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import math
import secrets

from agent_contracts import Capability, Mode, ProviderRoute, ToolRequest, ToolResult, digest, canonical
from provider_profiles import validate_url

FUNCTION = "agent-function-v1"
STRUCTURED_SCHEMA = "agent-structured-schema-v1"
STRUCTURED_OBJECT = "agent-structured-object-v1"
STRUCTURED_DIRECT = "agent-structured-direct-v2"
PROTOCOLS = {FUNCTION: Mode.FUNCTION, STRUCTURED_SCHEMA: Mode.STRUCTURED,
             STRUCTURED_OBJECT: Mode.STRUCTURED, STRUCTURED_DIRECT: Mode.STRUCTURED}
MAX_RESPONSE = 2 * 1024 * 1024
MAX_TOOLS_PER_TURN = 16
MAX_PROBE_ROUNDS = 3
MAX_PROBE_TOOLS = 3


class ProtocolError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class TransportFailure(Exception):
    """Trusted transport classification; never pass a vendor error body."""
    def __init__(self, kind):
        if kind not in {"unsupported", "rate_limit", "quota_refused", "refused",
                        "timeout", "uncertain", "preflight"}:
            raise ValueError("invalid transport failure")
        super().__init__(kind)
        self.kind = kind


def bind_route(profile_id, model, base_url, protocol):
    if protocol not in PROTOCOLS:
        raise ProtocolError("unknown_protocol")
    endpoint = validate_url(base_url)
    return ProviderRoute(profile_id, model, digest(endpoint), protocol,
                         PROTOCOLS[protocol], Capability.UNKNOWN)


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError("duplicate_json_key")
        result[key] = value
    return result


def strict_json(text):
    if not isinstance(text, str):
        raise ProtocolError("expected_json_text")
    if len(text.encode("utf-8", errors="replace")) > MAX_RESPONSE:
        raise ProtocolError("response_too_large")
    def reject_constant(_):
        raise ProtocolError("nonfinite_json")
    try:
        return json.loads(text, object_pairs_hook=_pairs, parse_constant=reject_constant)
    except (ValueError, RecursionError, UnicodeError) as exc:
        if isinstance(exc, ProtocolError):
            raise
        raise ProtocolError("invalid_json") from None


# Narrow explicit schema subset used by current CRM task schemas and probe.
# Fail closed on unknown constraints rather than silently ignoring them.
_SCHEMA_KEYS = {"type", "properties", "required", "additionalProperties", "items",
                "enum", "minimum", "maximum", "minItems", "maxItems",
                "minLength", "maxLength", "description", "title"}


def validate_value(value, schema, depth=0):
    if depth > 40 or not isinstance(schema, dict) or set(schema) - _SCHEMA_KEYS:
        raise ProtocolError("unsupported_schema")
    kind = schema.get("type")
    types = {"object": lambda v: isinstance(v, dict),
             "array": lambda v: isinstance(v, list),
             "string": lambda v: isinstance(v, str),
             "boolean": lambda v: type(v) is bool,
             "integer": lambda v: type(v) is int,
             "number": lambda v: type(v) is int or (type(v) is float and math.isfinite(v)),
             "null": lambda v: v is None}
    if kind not in types or not types[kind](value):
        raise ProtocolError("schema_type_mismatch")
    if "enum" in schema and value not in schema["enum"]:
        raise ProtocolError("schema_enum_mismatch")
    if kind == "object":
        props = schema.get("properties", {})
        if not set(schema.get("required", [])) <= value.keys():
            raise ProtocolError("schema_required_missing")
        extras = value.keys() - props.keys()
        additional = schema.get("additionalProperties", True)
        if extras and additional is False:
            raise ProtocolError("schema_extra_fields")
        if not isinstance(additional, bool):
            raise ProtocolError("unsupported_schema")
        for k in value.keys() & props.keys():
            validate_value(value[k], props[k], depth+1)
    elif kind == "array":
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", MAX_RESPONSE):
            raise ProtocolError("schema_array_bounds")
        for item in value:
            validate_value(item, schema.get("items"), depth+1)
    elif kind == "string":
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", MAX_RESPONSE):
            raise ProtocolError("schema_string_bounds")
    elif kind in ("integer", "number"):
        if not schema.get("minimum", -math.inf) <= value <= schema.get("maximum", math.inf):
            raise ProtocolError("schema_number_bounds")
    return value


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict


@dataclass(frozen=True)
class Turn:
    calls: tuple
    final: dict | None
    assistant_message: dict
    usage: dict | None
    reported_model: str | None


def _model_matches(reported: str | None, expected: str) -> bool:
    if not reported or not expected:
        return False
    if reported == expected:
        return True
    # Allow dated snapshot aliases (e.g. gpt-4o -> gpt-4o-2024-08-06).
    return reported.startswith(expected + "-") or expected.startswith(reported + "-")


def _usage(raw):
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ProtocolError("invalid_usage")
    fields = ("prompt_tokens", "completion_tokens", "total_tokens")
    result = {k: raw[k] for k in fields if k in raw}
    if any(type(v) is not int or v < 0 for v in result.values()):
        raise ProtocolError("invalid_usage")
    # Reasoning/cached tokens can make total_tokens exceed prompt + completion;
    # only reject when total_tokens is strictly smaller than prompt + completion.
    if len(result) == 3 and result["total_tokens"] < result["prompt_tokens"] + result["completion_tokens"]:
        raise ProtocolError("invalid_usage_total")
    return result or None


def received_usage(raw, route):
    """Provider-reported accounting only, not business-result admission.

    A valid bound outer envelope can report usage even when its inner
    tool arguments or business JSON are invalid. Never trust a mismatched
    model, malformed outer envelope or inconsistent token arithmetic.
    """
    try:
        value = strict_json(raw)
        if not isinstance(value, dict) or not _model_matches(value.get("model"), route.model) or value.get("error"):
            return None
        return _usage(value.get("usage"))
    except (ProtocolError, TypeError, ValueError):
        return None


class ProtocolAdapter:
    """Pure message codec. Caller owns authorization and execution; no I/O."""
    def __init__(self, route, tools, final_schema):
        if route.protocol_version not in PROTOCOLS or route.mode != PROTOCOLS[route.protocol_version]:
            raise ProtocolError("route_protocol_mismatch")
        self.route = route
        self.final_schema = json.loads(canonical(final_schema))
        tools = tuple(tools)
        if len(tools) > MAX_TOOLS_PER_TURN or any(not t.name or len(t.name) > 64 for t in tools):
            raise ProtocolError("invalid_tool_specs")
        self.tools = {t.name: ToolSpec(t.name, t.description, json.loads(canonical(t.parameters))) for t in tools}
        if len(self.tools) != len(tools):
            raise ProtocolError("duplicate_tool_spec")
        self.seen_ids = set()
        self.pending = ()

    @property
    def structured(self):
        return self.route.mode == Mode.STRUCTURED

    @property
    def direct(self):
        return self.route.protocol_version == STRUCTURED_DIRECT

    def _envelope_schema(self):
        if self.direct:
            # JSON Schema applies to the business object, not a quoted JSON
            # string. The inactive branch is null. Local validation below
            # enforces action exclusivity and exact name/parameter binding.
            alternatives=[t.parameters for t in self.tools.values()]
            argument_schema={"anyOf":alternatives} if alternatives else {
                "type":"object","properties":{},"additionalProperties":False}
            call={"type":"object","additionalProperties":False,
                  "properties":{"id":{"type":"string"},"name":{
                      "type":"string",**({"enum":list(self.tools)} if self.tools else {})},
                      "arguments":argument_schema},
                  "required":["id","name","arguments"]}
            return {"type":"object","additionalProperties":False,
                    "properties":{"action":{"type":"string","enum":["tool_requests","final"]},
                        "tool_requests":{"type":"array","items":call,
                                         "maxItems":MAX_TOOLS_PER_TURN if self.tools else 0},
                        "final_result":{"anyOf":[self.final_schema,{"type":"null"}]}},
                    "required":["action","tool_requests","final_result"]}
        # Parameter schemas differ by tool; a JSON string avoids unsupported
        # schema unions. Exact per-tool validation still happens locally.
        call = {"type":"object", "additionalProperties":False,
                "properties":{"id":{"type":"string"}, "name":{"type":"string"},
                              "arguments_json":{"type":"string"}},
                "required":["id","name","arguments_json"]}
        # Schema-compatible mutually exclusive branches: the inactive payload
        # is an empty list or an empty string; final JSON is validated locally.
        return {"type":"object", "additionalProperties":False,
                "properties":{"action":{"type":"string","enum":["tool_requests","final"]},
                              "tool_requests":{"type":"array","items":call},
                              "final_json":{"type":"string"}},
                "required":["action","tool_requests","final_json"]}

    def payload(self, messages):
        if self.pending:
            raise ProtocolError("tool_results_pending")
        body = {"model":self.route.model, "messages":json.loads(canonical(messages)), "stream":False}
        specs = [{"name":t.name,"description":t.description,"parameters":t.parameters} for t in self.tools.values()]
        if self.structured:
            instruction = ("Return only one JSON object with action, tool_requests and final_json. "
                           "For tool_requests, emit nonempty calls with unique id, name, arguments_json "
                           "(a JSON object encoded as a string); final_json must be empty. "
                           "For final, tool_requests must be empty and final_json must be the "
                           "final object encoded as a JSON string. Do not invent tool results. "
                           "Tools: " + canonical(specs) + " Final schema: " + canonical(self.final_schema))
            if self.direct:
                instruction=("Return one JSON object with action, tool_requests and final_result. "
                    "For tool_requests, return a nonempty list of calls (id, name, arguments object), "
                    "and final_result=null. For final, tool_requests=[] and final_result must be "
                    "the actual business object matching its schema, never a quoted JSON string. "
                    "Use unique ids. Match the chosen tool's exact parameter schema; never invent tool results. "
                    "Tools: "+canonical(specs)+" Final schema: "+canonical(self.final_schema))
            body["messages"].insert(0, {"role":"system","content":instruction})
            body["response_format"] = ({"type":"json_schema","json_schema":{
                "name":"agent_turn","strict":True,"schema":self._envelope_schema()}}
                if self.route.protocol_version in (STRUCTURED_SCHEMA,STRUCTURED_DIRECT) else {"type":"json_object"})
        elif specs:
            body["tools"] = [{"type":"function","function":t} for t in specs]
            body["tool_choice"] = "auto"
            body["messages"].insert(0, {"role":"system","content":
                "Use declared tools as needed; final response must be a single JSON object matching: "
                + canonical(self.final_schema)})
        else:
            body["messages"].insert(0, {"role":"system","content":
                "Return only JSON matching: " + canonical(self.final_schema)})
        return body

    def decode(self, raw):
        if self.pending:
            raise ProtocolError("tool_results_pending")
        data = strict_json(raw)
        if not isinstance(data, dict) or data.get("error"):
            raise ProtocolError("invalid_response_envelope")
        choices = data.get("choices")
        if not isinstance(choices,list) or len(choices) != 1 or not isinstance(choices[0],dict):
            raise ProtocolError("invalid_choices")
        choice = choices[0]
        msg = choice.get("message")
        if not isinstance(msg,dict) or msg.get("role") != "assistant":
            raise ProtocolError("invalid_message")
        reason = choice.get("finish_reason")
        if msg.get("refusal") or reason == "content_filter":
            raise ProtocolError("model_refusal")
        usage = _usage(data.get("usage"))
        model = data.get("model")
        if model is not None and (not isinstance(model,str) or not model.strip()):
            raise ProtocolError("invalid_reported_model")
        if not _model_matches(model, self.route.model):
            raise ProtocolError("reported_model_mismatch")
        content = msg.get("content")
        raw_calls = msg.get("tool_calls")
        if msg.get("function_call"):
            raise ProtocolError("legacy_function_call_unsupported")
        if self.structured:
            if raw_calls or reason != "stop":
                raise ProtocolError("unexpected_structured_response")
            if self.direct:
                obj=strict_json(content)
                # Deliberately validate the v2 discriminated union locally
                # instead of broadening the generic schema validator.
                if not isinstance(obj,dict):
                    raise ProtocolError("schema_type_mismatch")
                required={"action","tool_requests","final_result"}
                if required-obj.keys():raise ProtocolError("schema_required_missing")
                if obj.keys()-required:raise ProtocolError("schema_extra_fields")
                if obj["action"] not in ("tool_requests","final"):
                    raise ProtocolError("schema_enum_mismatch")
                calls=obj["tool_requests"]
                if not isinstance(calls,list):raise ProtocolError("schema_type_mismatch")
                if obj["action"]=="final":
                    if calls or obj["final_result"] is None:
                        raise ProtocolError("mixed_or_missing_action")
                    if not isinstance(obj["final_result"],dict):
                        raise ProtocolError("schema_type_mismatch")
                    return Turn((),validate_value(obj["final_result"],self.final_schema),
                                {"role":"assistant","content":content},usage,model)
                if not calls or obj["final_result"] is not None:
                    raise ProtocolError("mixed_or_missing_action")
                if len(calls)>MAX_TOOLS_PER_TURN:raise ProtocolError("too_many_tool_calls")
                for call in calls:
                    if not isinstance(call,dict):raise ProtocolError("schema_type_mismatch")
                    keys={"id","name","arguments"}
                    if keys-call.keys():raise ProtocolError("schema_required_missing")
                    if call.keys()-keys:raise ProtocolError("schema_extra_fields")
                    if not isinstance(call["arguments"],dict):raise ProtocolError("invalid_tool_arguments")
                entries=[(c["id"],c["name"],c["arguments"]) for c in calls]
                assistant={"role":"assistant","content":content}
            else:
                obj = validate_value(strict_json(content), self._envelope_schema())
                calls = obj["tool_requests"]
                if obj["action"] == "final":
                    if calls or not obj["final_json"]:
                        raise ProtocolError("mixed_or_missing_action")
                    return Turn((), validate_value(strict_json(obj["final_json"]),self.final_schema),
                                {"role":"assistant","content":content},usage,model)
                if not calls or obj["final_json"]:
                    raise ProtocolError("mixed_or_missing_action")
                entries = [(c["id"],c["name"],c["arguments_json"]) for c in calls]
                assistant = {"role":"assistant","content":content}
        elif reason == "tool_calls":
            if not isinstance(raw_calls,list) or not raw_calls or (content is not None and content != ""):
                raise ProtocolError("invalid_function_calls")
            entries = []
            for call in raw_calls:
                if not isinstance(call,dict) or call.get("type") != "function" or not isinstance(call.get("function"),dict):
                    raise ProtocolError("invalid_function_call")
                fn = call["function"]
                entries.append((call.get("id"),fn.get("name"),fn.get("arguments")))
            assistant = {"role":"assistant","content":None,"tool_calls":raw_calls}
        else:
            if reason != "stop" or raw_calls:
                raise ProtocolError("incomplete_final")
            return Turn((),validate_value(strict_json(content),self.final_schema),
                        {"role":"assistant","content":content},usage,model)
        if len(entries) > MAX_TOOLS_PER_TURN:
            raise ProtocolError("too_many_tool_calls")
        result = []
        ids = set()
        for call_id, name, args in entries:
            if not isinstance(call_id,str) or not call_id.strip() or len(call_id)>128 or call_id in self.seen_ids or call_id in ids:
                raise ProtocolError("invalid_or_duplicate_call_id")
            if not isinstance(name,str) or name not in self.tools:
                raise ProtocolError("unknown_tool")
            arguments = validate_value(args if self.direct else strict_json(args),self.tools[name].parameters)
            if not isinstance(arguments,dict):
                raise ProtocolError("invalid_tool_arguments")
            ids.add(call_id)
            result.append(ToolRequest(call_id,name,arguments))
        self.seen_ids.update(ids)
        self.pending = tuple(c.call_id for c in result)
        return Turn(tuple(result),None,assistant,usage,model)

    def append_results(self, messages, turn, results):
        results = tuple(results)
        if not self.pending or tuple(c.call_id for c in turn.calls) != self.pending:
            raise ProtocolError("no_matching_pending_calls")
        if any(not isinstance(r,ToolResult) for r in results) or tuple(r.call_id for r in results) != self.pending:
            raise ProtocolError("tool_result_id_mismatch")
        additions = [turn.assistant_message]
        for r in results:
            payload = canonical({"status":r.status,"data":r.data,"error_code":r.error_code})
            if self.structured:
                additions.append({"role":"user","content":canonical({
                    "type":"tool_result","tool_call_id":r.call_id,"result":strict_json(payload)})})
            else:
                additions.append({"role":"tool","tool_call_id":r.call_id,"content":payload})
        self.pending = ()
        return json.loads(canonical([*messages,*additions]))


ECHO = ToolSpec("echo_token","Return the challenge token for a synthetic slot.",
                {"type":"object","properties":{"slot":{"type":"string","enum":["a","b","c"]}},
                 "required":["slot"],"additionalProperties":False})
FINAL = {"type":"object","properties":{"tokens":{"type":"array","items":{"type":"string"},
          "minItems":3,"maxItems":3}},"required":["tokens"],"additionalProperties":False}


@dataclass(frozen=True)
class ProbeReport:
    route: ProviderRoute
    tested_at: str
    capability: Capability
    reason: str
    request_count: int
    tool_count: int
    usage_by_round: tuple
    reported_models: tuple
    evidence_kind: str = "mock"

    def matches(self, route):
        return self.route == replace(route, capability=Capability.UNKNOWN)

    def admitted(self, route, *, isolated_test=False):
        # No mock evidence can enable production, even if marked supported.
        return bool(isolated_test and self.evidence_kind=="mock" and self.matches(route)
                    and self.capability == Capability.SUPPORTED)


class MockProbeRunner:
    """Independent bounded probe ledger. Only injected mock transports; no real API."""
    def __init__(self, *, mock_transport, isolated_test_enabled=False):
        self._transport = mock_transport
        self._enabled = isolated_test_enabled
        self._attempted = set()
        self.reports = []

    def run(self, route):
        if not self._enabled:
            raise ProtocolError("probe_disabled")
        route = replace(route,capability=Capability.UNKNOWN)
        if route in self._attempted:
            raise ProtocolError("probe_attempt_limit")
        self._attempted.add(route)
        adapter = ProtocolAdapter(route,[ECHO],FINAL)
        tokens = {k:secrets.token_hex(16) for k in ("a","b","c")}
        messages = [{"role":"user","content":
                     "Synthetic protocol probe: first call echo_token for slots a and b in one response, "
                     "then after receiving both results call slot c in a second response, then return "
                     "the three returned tokens in slot order in the final JSON. Do not guess tokens."}]
        calls = tools = 0
        usage = []
        models = []
        capability, reason = Capability.DEGRADED, "probe_incomplete"
        try:
            for index in range(MAX_PROBE_ROUNDS):
                body = adapter.payload(messages)
                calls += 1
                raw = self._transport(body)
                turn = adapter.decode(raw)
                usage.append(turn.usage)
                models.append(turn.reported_model)
                if index == 2:
                    if turn.calls or turn.final != {"tokens":[tokens[k] for k in ("a","b","c")]}:
                        raise ProtocolError("challenge_not_proven")
                    capability,reason = Capability.SUPPORTED,"synthetic_challenge_passed"
                    break
                expected = ("a","b") if index == 0 else ("c",)
                slots = tuple(c.arguments["slot"] for c in turn.calls)
                if len(slots)!=len(expected) or set(slots)!=set(expected) or tools+len(slots)>MAX_PROBE_TOOLS:
                    raise ProtocolError("probe_tool_sequence_mismatch")
                tools += len(slots)
                messages = adapter.append_results(messages,turn,
                    [ToolResult(c.call_id,"ok",{"token":tokens[c.arguments["slot"]]}) for c in turn.calls])
        except TransportFailure as exc:
            capability = Capability.UNSUPPORTED if exc.kind == "unsupported" else Capability.DEGRADED
            reason = exc.kind
        except TimeoutError:
            reason = "timeout"
        except ProtocolError as exc:
            reason = exc.code
        except Exception:
            reason = "transport_outcome_unknown"
        # A failed/uncertain response may still cost money; absent usage is unknown.
        usage.extend([None]*(calls-len(usage)))
        report = ProbeReport(route,datetime.now(timezone.utc).isoformat(),capability,reason,
                             calls,tools,tuple(usage),tuple(models))
        self.reports.append(report)
        return report
