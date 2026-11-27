"""P2 structured Task Rule policy contract.

This module is deliberately execution-free. It defines the machine protocol
for tasks.policy_json and the standard action vocabulary, but it does not
claim Tasks, mutate CRM business state, create drafts, approve, schedule, or
send anything.
"""
from __future__ import annotations

import json
import re
from typing import Any


TASK_RULE_VERSION = "task-rule-v1"

# P2.3 is the single machine action vocabulary. Human-facing prose belongs in
# tasks.action / tasks.note, never in policy action values.
ACTION_ENUM = (
    "analyze_reply",
    "prepare_followup",
    "prepare_referral",
    "research_contact",
    "retry_contact",
    "disable_bounced_contact",
    "pause_customer",
    "low_frequency",
    "close_customer_cycle",
    "re_score_customer",
    "prepare_email",
    "prepare_whatsapp",
    "human_review",
)
ACTION_SET = frozenset(ACTION_ENUM)

POLICY_ACTION_KEYS = (
    "on_reply",
    "on_no_reply",
    "on_bounce",
    "on_no_contact",
    "after_max_attempts",
)
POLICY_META_KEYS = (
    "channel",
    "allow_channel_switch",
    "requires_approval",
)
POLICY_KEYS = frozenset(POLICY_ACTION_KEYS + POLICY_META_KEYS)

CHANNEL_ENUM = ("email", "whatsapp", "linkedin", "phone", "web_form", "any")
CHANNEL_SET = frozenset(CHANNEL_ENUM)

_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]*$")


class TaskRulePolicyError(ValueError):
    """Raised when structured Task Rule input is malformed or unsupported."""


def normalize_action(value: Any, *, field: str = "action") -> str:
    action = str(value or "").strip().lower()
    if not action:
        raise TaskRulePolicyError(f"{field} must be a non-empty standard action")
    if action not in ACTION_SET:
        raise TaskRulePolicyError(
            f"{field} unsupported action: {action}; allowed={','.join(ACTION_ENUM)}"
        )
    return action


def _load_object(value: Any) -> dict[str, Any]:
    if value is None or value == "":
        return {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise TaskRulePolicyError(f"policy_json invalid JSON: {exc.msg}") from exc
    if not isinstance(value, dict):
        raise TaskRulePolicyError("policy_json must be a JSON object")
    return dict(value)


def normalize_policy(
    value: Any,
    *,
    default_requires_approval: bool = True,
) -> dict[str, Any]:
    """Validate and canonicalize one P2 policy object.

    Defaults are fail-closed: channel switching is disabled and approval is
    required unless a Task creator explicitly opts into a different internal
    policy. This module still never performs an approval or send.
    """
    raw = _load_object(value)
    unknown = sorted(set(raw) - POLICY_KEYS)
    if unknown:
        raise TaskRulePolicyError(
            "policy_json unsupported keys: " + ",".join(unknown)
        )

    out: dict[str, Any] = {}
    for key in POLICY_ACTION_KEYS:
        if key in raw and raw[key] not in (None, ""):
            out[key] = normalize_action(raw[key], field=key)

    if "channel" in raw and raw["channel"] not in (None, ""):
        channel = str(raw["channel"]).strip().lower()
        if channel not in CHANNEL_SET:
            raise TaskRulePolicyError(
                f"channel unsupported: {channel}; allowed={','.join(CHANNEL_ENUM)}"
            )
        out["channel"] = channel

    allow_switch = raw.get("allow_channel_switch", False)
    if not isinstance(allow_switch, bool):
        raise TaskRulePolicyError("allow_channel_switch must be boolean")
    out["allow_channel_switch"] = allow_switch

    approval = raw.get("requires_approval", default_requires_approval)
    if not isinstance(approval, bool):
        raise TaskRulePolicyError("requires_approval must be boolean")
    out["requires_approval"] = approval
    return out


def policy_to_json(
    value: Any,
    *,
    default_requires_approval: bool = True,
) -> str:
    policy = normalize_policy(
        value, default_requires_approval=default_requires_approval
    )
    return json.dumps(
        policy,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def normalize_task_rule(
    *,
    task_type: Any,
    policy: Any = None,
    rule_version: str = TASK_RULE_VERSION,
    trigger_type: Any = None,
    trigger_at: Any = None,
    attempt_index: Any = 0,
    max_attempts: Any = None,
    requires_approval: bool = True,
    auto_policy: Any = None,
    source_task_id: Any = None,
    source_event_id: Any = None,
    worker_state: Any = None,
    next_worker_at: Any = None,
) -> dict[str, Any]:
    """Build canonical DB-ready P2 rule fields without executing anything."""
    task_type_s = str(task_type or "").strip().lower()
    if not _SLUG_RE.fullmatch(task_type_s):
        raise TaskRulePolicyError("task_type must be a lowercase snake_case identifier")

    version = str(rule_version or "").strip()
    if not version:
        raise TaskRulePolicyError("rule_version must be non-empty")

    if not isinstance(requires_approval, bool):
        raise TaskRulePolicyError("requires_approval must be boolean")

    try:
        attempt = int(attempt_index)
    except (TypeError, ValueError) as exc:
        raise TaskRulePolicyError("attempt_index must be an integer") from exc
    if attempt < 0:
        raise TaskRulePolicyError("attempt_index must be >= 0")

    max_value = None
    if max_attempts not in (None, ""):
        try:
            max_value = int(max_attempts)
        except (TypeError, ValueError) as exc:
            raise TaskRulePolicyError("max_attempts must be an integer") from exc
        if max_value < 1:
            raise TaskRulePolicyError("max_attempts must be >= 1")
        if attempt > max_value:
            raise TaskRulePolicyError("attempt_index cannot exceed max_attempts")

    trigger = None
    if trigger_type not in (None, ""):
        trigger = str(trigger_type).strip().lower()
        if not _SLUG_RE.fullmatch(trigger):
            raise TaskRulePolicyError(
                "trigger_type must be a lowercase snake_case identifier"
            )

    state = None
    if worker_state not in (None, ""):
        state = str(worker_state).strip().lower()
        if not _SLUG_RE.fullmatch(state):
            raise TaskRulePolicyError(
                "worker_state must be a lowercase snake_case identifier"
            )

    normalized_policy = normalize_policy(
        policy, default_requires_approval=requires_approval
    )
    approval = normalized_policy["requires_approval"]

    return {
        "task_type": task_type_s,
        "rule_version": version,
        "trigger_type": trigger,
        "trigger_at": None if trigger_at in (None, "") else str(trigger_at).strip(),
        "attempt_index": attempt,
        "max_attempts": max_value,
        "requires_approval": 1 if approval else 0,
        "auto_policy": (
            None if auto_policy in (None, "")
            else normalize_action(auto_policy, field="auto_policy")
        ),
        "policy_json": policy_to_json(
            normalized_policy, default_requires_approval=approval
        ),
        "source_task_id": (
            None if source_task_id in (None, "") else str(source_task_id).strip()
        ),
        "source_event_id": (
            None if source_event_id in (None, "") else str(source_event_id).strip()
        ),
        "worker_state": state,
        "next_worker_at": (
            None if next_worker_at in (None, "") else str(next_worker_at).strip()
        ),
    }


def contract_snapshot() -> dict[str, Any]:
    """Stable read-only machine contract for diagnostics and future UI forms."""
    return {
        "rule_version": TASK_RULE_VERSION,
        "actions": list(ACTION_ENUM),
        "policy_action_keys": list(POLICY_ACTION_KEYS),
        "policy_meta_keys": list(POLICY_META_KEYS),
        "channels": list(CHANNEL_ENUM),
        "defaults": {
            "allow_channel_switch": False,
            "requires_approval": True,
        },
    }


def policy_snapshot(value: Any) -> dict[str, Any]:
    """Read-only parser for diagnostics/UI; malformed policies fail closed."""
    if value is None or value == "":
        return {"present": False, "valid": True, "policy": None, "error": None}
    try:
        policy = normalize_policy(value)
    except TaskRulePolicyError as exc:
        return {
            "present": True,
            "valid": False,
            "policy": None,
            "error": str(exc),
        }
    return {"present": True, "valid": True, "policy": policy, "error": None}
