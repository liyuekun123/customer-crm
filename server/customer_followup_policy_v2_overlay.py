"""P2-05 brake-only cadence overlay.

Pure/read-only decision logic. It can only allow V1, suppress a V1 candidate,
or reroute it for human/business workflow handling. It never creates outbound.
"""
from __future__ import annotations
import os
from typing import Any
from customer_followup_policy_v2_projector import project_customer
from customer_followup_policy_v2_migration_audit import audit_customer

BRAKE_FLAG = "POLICY_V2_BRAKE_ENABLED"

def enabled() -> bool:
    return str(os.getenv(BRAKE_FLAG, "")).strip().lower() in {"1","true","yes","on"}

def decide(conn, customer_id: str, stage: dict[str, Any], *, value_delta: str | None = None) -> dict[str, Any]:
    try:
        p=project_customer(conn, customer_id); a=audit_customer(conn, customer_id)
        v=p.get("projected") or {}; disposition=a.get("suggested_disposition") if a.get("in_scope") else None
        confidence=a.get("confidence") if a.get("in_scope") else None
        evidence={"relationship":v.get("relationship_state"),"tier":v.get("account_tier"),
                  "opportunity_stage":v.get("opportunity_stage"),"disposition":disposition,
                  "confidence":confidence,"stage_index":stage.get("index"),"value_delta":value_delta or "none"}
        # Only high-confidence historical dispositions may brake execution.
        if confidence=="high" and disposition in {"local_source","incumbent_supplier"}:
            return {"action":"suppress","reason":disposition,"evidence":evidence}
        # Only structured opportunity truth or explicit commercial dispositions
        # may leave cold cadence. Generic "engaged"/Tier A is not enough.
        direct_commercial = confidence=="high" and disposition in {"quote_requested","sample_requested"} and a.get("evidence_level") in {"customer_inbound","structured_opportunity"}
        if v.get("opportunity_stage") in {"qualified","quote_sample","trial","negotiating","won"} or direct_commercial:
            return {"action":"reroute","reason":"active_opportunity","route":"commercial_opportunity","evidence":evidence}
        if v.get("account_tier")=="C":
            return {"action":"suppress","reason":"tier_c_cadence_complete","evidence":evidence}
        # D14+ brake is intentionally conservative in the first takeover:
        # only B/C may be stopped for missing value. "unclassified" is not B.
        if int(stage.get("index") or 0)>=3 and v.get("account_tier") in {"B","C"} and (value_delta or "none")=="none":
            return {"action":"suppress","reason":"value_delta_missing","evidence":evidence}
        return {"action":"allow","reason":"cold_cadence_fallback","evidence":evidence}
    except Exception as exc:
        # Fail open: V2 must never break V1 cadence on overlay/runtime errors.
        return {"action":"allow","reason":"overlay_error_fail_open","error":type(exc).__name__,"evidence":{"customer_id":customer_id}}

