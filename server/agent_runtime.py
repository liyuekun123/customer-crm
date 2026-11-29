"""AG-01 isolated Runtime entry; no production integration or network transport."""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable
import json
from agent_contracts import (AgentRequest, AgentResult, Capability, ProviderRoute,
                             Status, VERSION, canonical, digest)
from provider_result_receipt import _validate

HTTP_GATEWAY_DEFAULT_ENABLED = False

@dataclass(frozen=True)
class AdapterResponse:
    business_result: dict
    provider_actual: ProviderRoute
    receipt_id: str | None = None
    usage: dict | None = None

class AgentRuntime:
    def __init__(self, *, adapter: Callable[[AgentRequest], AdapterResponse] | None = None,
                 research_loop=None,
                 isolated_test_enabled: bool = False,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 admission_check=None):
        self._adapter = adapter
        self._research_loop = research_loop
        self._enabled = isolated_test_enabled
        self._clock = clock
        self._admission_check = admission_check

    def run(self, request: AgentRequest) -> AgentResult:
        def refused(status, code):
            return AgentResult(status, None, {}, None, {}, None, None, code, code)
        if not self._enabled:
            return refused(Status.REJECTED, "runtime_disabled")
        if not isinstance(request, AgentRequest) or request.contract_version != VERSION:
            return refused(Status.REJECTED, "invalid_contract")
        if digest(request.context) != request.input_snapshot_hash:
            return refused(Status.REJECTED, "snapshot_mismatch")
        if request.provider_route.capability != Capability.SUPPORTED:
            return refused(Status.REJECTED, "capability_not_verified")
        if self._clock() >= request.deadline:
            return refused(Status.BUDGET_EXHAUSTED, "deadline_expired")
        # Optional explicit isolated qualification path. Existing diagnostic
        # tests may exercise the transport without quality admission; none of
        # these paths grant production authorization.
        if self._admission_check is not None:
            try:
                decision=self._admission_check(request)
                if (not isinstance(decision,dict) or decision.get("eligible") is not True
                        or decision.get("production_admission") is not False):
                    return refused(Status.REJECTED,"model_task_not_admitted")
            except Exception:
                return refused(Status.REJECTED,"model_task_admission_unavailable")
        # Explicit isolated AG-05 gateway loop. Existing single-call
        # adapters/native behavior are unchanged; AG-09 owns live admission.
        if self._research_loop is not None:
            try:
                result=self._research_loop.run(request)
                if not isinstance(result,AgentResult) or result.provider_actual!=request.provider_route:
                    return refused(Status.REJECTED,"invalid_loop_response")
                if result.status==Status.COMPLETED:
                    _validate(result.business_result,request.business_schema)
                elif result.business_result is not None:
                    return refused(Status.REJECTED,"unexpected_partial_business_result")
                return result
            except Exception:
                return refused(Status.RESULT_UNCERTAIN,"loop_outcome_unknown")
        # AG-02 supplies adapters; AG-09 durable admission.
        # Never retry an uncertain outcome in the foundational runtime.
        try:
            response = self._adapter(request)
        except Exception:
            return refused(Status.RESULT_UNCERTAIN, "adapter_outcome_unknown")
        if not isinstance(response, AdapterResponse):
            return refused(Status.REJECTED, "invalid_adapter_response")
        if response.provider_actual != request.provider_route:
            return refused(Status.REJECTED, "provider_binding_mismatch")
        try:
            _validate(response.business_result, request.business_schema)
            result = json.loads(canonical(response.business_result))
            usage = json.loads(canonical(response.usage or {}))
        except (ValueError, TypeError):
            return refused(Status.REJECTED, "invalid_business_result")
        research = result.get("research") if isinstance(result.get("research"), dict) else {}
        return AgentResult(Status.COMPLETED, result, research, None, usage,
                           response.receipt_id, response.provider_actual, "adapter_final")
