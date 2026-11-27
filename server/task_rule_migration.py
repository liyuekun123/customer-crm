"""P2.5 legacy Task -> structured Task Rule migration.

Phase A is read-only planning. Phase B only migrates four high-confidence
legacy patterns. Phase C remains legacy. No customer status, action/note,
outbox, approval, schedule, or send state is changed here.
"""
from __future__ import annotations

from collections import Counter
import re
from typing import Any

from db import get_conn, now_str
import services as SV
import task_rule_policy as TRP
import task_work_service as TWS


MIGRATION_VERSION = "legacy-task-rule-v1"
HIGH_CONFIDENCE_TYPES = (
    "no_reply_followup",
    "waiting_reply",
    "internal_review",
    "pause_if_no_reply",
)

STRUCTURED_FIELDS = (
    "task_type", "rule_version", "trigger_type", "trigger_at",
    "attempt_index", "max_attempts", "requires_approval", "auto_policy",
    "policy_json", "source_task_id", "source_event_id", "worker_state",
    "next_worker_at",
)


def _text(task: dict[str, Any]) -> str:
    return " ".join(
        str(task.get(k) or "") for k in ("action", "note", "kind")
    ).strip()


def _channel(task: dict[str, Any]) -> str:
    text = _text(task).lower()
    has_wa = bool(re.search(r"whatsapp|\\bwa\\b|what[’\']?sapp", text, re.I))
    has_email = bool(re.search(r"email|e-mail|邮件|邮箱|发信", text, re.I))
    if has_wa and not has_email:
        return "whatsapp"
    if has_email and not has_wa:
        return "email"
    return "any"


def _explicit_waiting_reply(task: dict[str, Any]) -> bool:
    text = _text(task)
    return bool(re.search(
        r"等待.*回复|观察.*回复|检查.*回复|复核.*回复|check.*repl|waiting[_ -]?reply",
        text,
        re.I,
    ))


def _explicit_pause_no_reply(task: dict[str, Any]) -> bool:
    text = _text(task)
    return bool(
        re.search(r"无回复|未回复|没有回复|仍无回复|回复.*则.*暂停", text, re.I)
        and re.search(r"暂停|安静收尾|停止联系", text, re.I)
    )


def _explicit_low_frequency_no_reply(task: dict[str, Any]) -> bool:
    text = _text(task)
    return bool(
        re.search(r"无回复|未回复|没有回复|仍无回复", text, re.I)
        and re.search(
            r"转低频|低频观察|低频收尾|降低频率|停止高频|不再重复发送",
            text,
            re.I,
        )
    )


def _eligible_target(
    task: dict[str, Any], classification: dict[str, Any]
) -> tuple[str | None, str]:
    inferred = str(classification.get("inferred_task_type") or "")
    source = str(classification.get("inference_source") or "")
    confidence = float(classification.get("inference_confidence") or 0)

    # A terminal "no reply -> pause" rule is more specific than the generic
    # no_reply_followup classifier and must win before the generic branch.
    if (
        inferred in {"no_reply_followup", "internal_review", "pause_if_no_change"}
        and confidence >= 0.90
        and _explicit_pause_no_reply(task)
    ):
        return "pause_if_no_reply", "explicit_pause_after_no_reply"
    if (
        inferred == "no_reply_followup"
        and source == "rule:no_reply"
        and confidence >= 0.90
    ):
        return "no_reply_followup", (
            "explicit_low_frequency_after_no_reply"
            if _explicit_low_frequency_no_reply(task)
            else "explicit_no_reply_branch"
        )
    if (
        inferred == "waiting_reply"
        and source == "rule:waiting_reply"
        and confidence >= 0.80
        and _explicit_waiting_reply(task)
    ):
        return "waiting_reply", "explicit_waiting_reply"
    if inferred == "internal_review" and confidence >= 0.90:
        return "internal_review", "explicit_internal_review"
    return None, "complex_or_low_confidence_legacy"


def _rule_for(task: dict[str, Any], target_type: str) -> dict[str, Any]:
    due = str(task.get("due_date") or "").strip() or None
    event_id = str(task.get("event_id") or "").strip() or None
    channel = _channel(task)

    if target_type == "no_reply_followup":
        terminal_low_frequency = _explicit_low_frequency_no_reply(task)
        no_reply_action = "low_frequency" if terminal_low_frequency else "prepare_followup"
        approval = not terminal_low_frequency
        return TRP.normalize_task_rule(
            task_type=target_type,
            trigger_type="no_reply_at", trigger_at=due,
            attempt_index=0, max_attempts=2,
            requires_approval=approval, auto_policy=no_reply_action,
            policy={
                "on_reply": "analyze_reply",
                "on_no_reply": no_reply_action,
                "on_bounce": "disable_bounced_contact",
                "after_max_attempts": "low_frequency",
                "channel": channel,
                "allow_channel_switch": False,
                "requires_approval": approval,
            },
            source_event_id=event_id,
            worker_state="migrated_pending",
            next_worker_at=due,
        )
    if target_type == "waiting_reply":
        return TRP.normalize_task_rule(
            task_type=target_type,
            trigger_type="reply_check_at", trigger_at=due,
            attempt_index=0, requires_approval=False,
            policy={
                "on_reply": "analyze_reply",
                "channel": channel,
                "allow_channel_switch": False,
                "requires_approval": False,
            },
            source_event_id=event_id,
            worker_state="migrated_pending",
            next_worker_at=due,
        )
    if target_type == "internal_review":
        return TRP.normalize_task_rule(
            task_type=target_type,
            trigger_type="due_at", trigger_at=due,
            attempt_index=0,
            requires_approval=False,
            policy={
                "on_reply": "analyze_reply",
                "channel": channel,
                "allow_channel_switch": False,
                "requires_approval": False,
            },
            source_event_id=event_id,
            worker_state="migrated_pending",
            next_worker_at=due,
        )
    if target_type == "pause_if_no_reply":
        return TRP.normalize_task_rule(
            task_type=target_type,
            trigger_type="no_reply_at", trigger_at=due,
            attempt_index=0,
            requires_approval=False, auto_policy="pause_customer",
            policy={
                "on_reply": "analyze_reply",
                "on_no_reply": "pause_customer",
                "channel": channel,
                "allow_channel_switch": False,
                "requires_approval": False,
            },
            source_event_id=event_id,
            worker_state="migrated_pending",
            next_worker_at=due,
        )
    raise ValueError(f"unsupported migration target: {target_type}")


def plan_task(task: dict[str, Any]) -> dict[str, Any]:
    classification = TWS.classify_task(task)
    target_type, reason = _eligible_target(task, classification)
    rule = _rule_for(task, target_type) if target_type else None
    return {
        "id": task.get("id"),
        "customer_id": task.get("customer_id"),
        "action": task.get("action"),
        "note": task.get("note"),
        "status": task.get("status"),
        "kind": task.get("kind"),
        "due_date": task.get("due_date"),
        "inferred_task_type": classification.get("inferred_task_type"),
        "inference_source": classification.get("inference_source"),
        "inference_confidence": classification.get("inference_confidence"),
        "eligible": bool(target_type),
        "target_task_type": target_type,
        "reason": reason,
        "rule": rule,
    }


def migration_snapshot(*, conn=None, limit: int = 1000) -> dict[str, Any]:
    """Phase A: infer legacy open Tasks without writing anything."""
    own = conn is None
    conn = conn or get_conn()
    try:
        rows = [
            dict(r) for r in conn.execute(
                """SELECT * FROM tasks
                   WHERE status='open'
                     AND (task_type IS NULL OR trim(task_type)='')
                   ORDER BY COALESCE(due_date,'9999-12-31 23:59'),id
                   LIMIT ?""",
                (max(1, min(int(limit), 5000)),),
            )
        ]
        items = [plan_task(row) for row in rows]
        inferred_counts = Counter(
            str(x.get("inferred_task_type") or "unknown") for x in items
        )
        candidate_counts = Counter(
            str(x.get("target_task_type")) for x in items if x.get("eligible")
        )
        return {
            "migration_version": MIGRATION_VERSION,
            "phase": "read_only_plan",
            "legacy_open": len(items),
            "candidate_count": sum(candidate_counts.values()),
            "complex_legacy_count": sum(1 for x in items if not x["eligible"]),
            "candidate_counts": dict(sorted(candidate_counts.items())),
            "inferred_counts": dict(sorted(inferred_counts.items())),
            "items": items,
        }
    finally:
        if own:
            conn.close()


def apply_high_confidence(*, conn=None, limit: int = 1000) -> dict[str, Any]:
    """Phase B: write only high-confidence structured metadata.

    Does not change customer status, Task status, action/note, or outbound state.
    """
    own = conn is None
    conn = conn or get_conn()
    migrated: list[str] = []
    skipped: list[str] = []
    try:
        snapshot = migration_snapshot(conn=conn, limit=limit)
        now = now_str()
        for item in snapshot["items"]:
            if not item["eligible"]:
                continue
            rule = item["rule"] or {}
            tid = str(item["id"])
            cur = conn.execute(
                """UPDATE tasks SET
                     task_type=?,rule_version=?,trigger_type=?,trigger_at=?,
                     attempt_index=?,max_attempts=?,requires_approval=?,auto_policy=?,
                     policy_json=?,source_task_id=?,source_event_id=?,worker_state=?,
                     next_worker_at=?,migration_version=?,
                     inferred_task_type=?,inference_source=?,inference_confidence=?,
                     inference_rule_version=?,updated_at=?
                   WHERE id=? AND status='open'
                     AND (task_type IS NULL OR trim(task_type)='')
                     AND (rule_version IS NULL OR trim(rule_version)='')
                     AND (policy_json IS NULL OR trim(policy_json)='')""",
                (
                    rule.get("task_type"), rule.get("rule_version"),
                    rule.get("trigger_type"), rule.get("trigger_at"),
                    rule.get("attempt_index"), rule.get("max_attempts"),
                    rule.get("requires_approval"), rule.get("auto_policy"),
                    rule.get("policy_json"), rule.get("source_task_id"),
                    rule.get("source_event_id"), rule.get("worker_state"),
                    rule.get("next_worker_at"), MIGRATION_VERSION,
                    item.get("inferred_task_type"), item.get("inference_source"),
                    item.get("inference_confidence"), TWS.RULE_VERSION, now, tid,
                ),
            )
            if cur.rowcount != 1:
                skipped.append(tid)
                continue
            SV.log_change(
                conn, "tasks", tid, "task_type", None, rule.get("task_type"),
                reason=f"P2.5 high-confidence migration {MIGRATION_VERSION}",
                actor="task_rule_migration",
            )
            migrated.append(tid)
        if own:
            conn.commit()
        return {
            "migration_version": MIGRATION_VERSION,
            "migrated": migrated,
            "migrated_count": len(migrated),
            "skipped": skipped,
            "customer_status_changed": False,
            "task_status_changed": False,
            "action_note_changed": False,
        }
    except Exception:
        if own:
            conn.rollback()
        raise
    finally:
        if own:
            conn.close()


def rollback_migration(*, conn=None, limit: int = 1000) -> dict[str, Any]:
    """Rollback only untouched migrated_pending rows from this migration version."""
    own = conn is None
    conn = conn or get_conn()
    rolled_back: list[str] = []
    blocked: list[str] = []
    try:
        rows = [
            dict(r) for r in conn.execute(
                """SELECT id,worker_state FROM tasks
                   WHERE migration_version=?
                   ORDER BY id LIMIT ?""",
                (MIGRATION_VERSION, max(1, min(int(limit), 5000))),
            )
        ]
        now = now_str()
        for row in rows:
            tid = str(row["id"])
            if str(row.get("worker_state") or "") != "migrated_pending":
                blocked.append(tid)
                continue
            assignments = ",".join(f"{field}=NULL" for field in STRUCTURED_FIELDS)
            cur = conn.execute(
                f"""UPDATE tasks SET {assignments},migration_version=NULL,updated_at=?
                    WHERE id=? AND migration_version=?
                      AND worker_state='migrated_pending'""",
                (now, tid, MIGRATION_VERSION),
            )
            if cur.rowcount != 1:
                blocked.append(tid)
                continue
            SV.log_change(
                conn, "tasks", tid, "task_type", "structured", None,
                reason=f"P2.5 rollback {MIGRATION_VERSION}",
                actor="task_rule_migration",
            )
            rolled_back.append(tid)
        if own:
            conn.commit()
        return {
            "migration_version": MIGRATION_VERSION,
            "rolled_back": rolled_back,
            "rolled_back_count": len(rolled_back),
            "blocked": blocked,
            "customer_status_changed": False,
            "task_status_changed": False,
            "action_note_changed": False,
        }
    except Exception:
        if own:
            conn.rollback()
        raise
    finally:
        if own:
            conn.close()
