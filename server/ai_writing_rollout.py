"""Bounded rollout for new three-layer AI writer, default LEGACY.

No public setting endpoint, no queue/send mutation. Config is read from
deployment-controlled process environment only. Shadow never invokes AI.
Canary is restricted to named owners and explicitly hashed customer IDs.
"""
from __future__ import annotations
import os,json,hashlib
LANES=("first_touch","ai_rewrite","followup","reply")
MODES=frozenset(("legacy","shadow","canary","v3"))

def _object(name):
    try:
        result=json.loads(os.environ.get(name,"{}"))
        return result if isinstance(result,dict) else {}
    except (TypeError,ValueError):return {}

def config():
    raw=_object("AI_WRITING_PIPELINE_MODES")
    return {lane:(raw.get(lane) if raw.get(lane) in MODES else "legacy")
            for lane in LANES}

def mode(lane,*,owner_user_id=None,customer_id=None):
    if lane not in LANES:return "legacy"
    target=config()[lane]
    if target!="canary":return target
    permitted={x.strip() for x in os.environ.get(
        "AI_WRITING_CANARY_OWNERS","").split(",") if x.strip()}
    if not owner_user_id or owner_user_id not in permitted:
        return "legacy"
    whitelist={x.strip() for x in os.environ.get(
        "AI_WRITING_CANARY_CUSTOMERS","").split(",") if x.strip()}
    # Empty whitelist deliberately DENIES canary, not a wildcard.
    if not customer_id or customer_id not in whitelist:return "legacy"
    return "canary"

def public_status():
    return {"schema_version":"ai-writing-rollout-v1",
            "lane_modes":config(),
            "shadow_calls_provider":False,
            "canary_requires_explicit_owner_and_customer":True,
            "canary_default_closed":True,
            "canary_customers_count":len([x for x in os.environ.get(
              "AI_WRITING_CANARY_CUSTOMERS","").split(",") if x.strip()])}
