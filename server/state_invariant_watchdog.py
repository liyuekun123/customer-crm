"""P2-02 cross-worker task state invariants and deterministic self-healing.

This watchdog never approves, schedules, sends, or edits outbound content. It only
repairs deterministic task-state drift and freezes repeated no-progress transitions.
"""
from __future__ import annotations

import datetime
import json
from collections import defaultdict
from typing import Any

from db import now_str
import notification_service as NS
import services as SV

VERSION = "state-invariant-watchdog-v1"
REPEAT_THRESHOLD = 3
REPEAT_WINDOW_MINUTES = 120
STATE_CHURN_THRESHOLD = 3


def _dt(value: Any) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(str(value)[:19])
    except (TypeError, ValueError):
        return None


def _active_outboxes(conn, task_id: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for channel, table in (("email", "email_outbox"), ("whatsapp", "whatsapp_outbox")):
        for raw in conn.execute(
            f"""SELECT id,status,approval_status,created_at,updated_at
                 FROM {table}
                 WHERE task_id=? AND status NOT IN ('sent','cancelled')
                   AND COALESCE(approval_status,'') IN ('awaiting_approval','approved')
                 ORDER BY COALESCE(updated_at,created_at) DESC,id DESC""",
            (task_id,),
        ).fetchall():
            rows.append({"channel": channel, **dict(raw)})
    return rows


_AUTO_RECOVERABLE_GATE_TYPES = frozenset({
    "no_contact", "no_valid_email", "no_confirmed_whatsapp",
    "no_timezone", "website_unavailable",
})


def _reconcile_pre_exhausted_human_gates(conn, *, now: datetime.datetime) -> dict[str, Any]:
    """Undo premature needs_human while deterministic Gate Recovery is still available."""
    import task_gate_service as TGS

    rows = [dict(r) for r in conn.execute(
        """SELECT DISTINCT t.* FROM tasks t
           JOIN task_gates g ON g.task_id=t.id AND g.status='open'
           WHERE t.status='open' AND t.processing_state='needs_human'
           ORDER BY t.id"""
    ).fetchall()]
    repaired: list[dict[str, Any]] = []
    preserved: list[dict[str, Any]] = []
    for task in rows:
        gate = TGS.current_gate(conn, task["id"])
        if not gate:
            continue
        recovery = TGS.recovery_state(gate, now=now)
        gate_type = str(gate.get("gate_type") or "")
        if (
            gate_type not in _AUTO_RECOVERABLE_GATE_TYPES
            or recovery.get("state") == "exhausted"
            or gate.get("finalized_at")
        ):
            preserved.append({
                "task_id": task["id"],
                "gate_type": gate_type,
                "recovery_state": recovery.get("state"),
            })
            continue
        next_check = recovery.get("next_check_at") or gate.get("next_check_at") or now_str()
        old_action = str(task.get("action") or "")
        action = "Agent自动恢复中：Gate 尚未耗尽；到期后由 Recovery Worker 继续核验"
        conn.execute(
            """UPDATE tasks
               SET processing_state='idle',action=?,due_date=?,next_worker_at=?,
                   claimed_by=NULL,claimed_at=NULL,lease_until=NULL,updated_at=?
               WHERE id=? AND status='open' AND processing_state='needs_human'""",
            (action, next_check, next_check, now_str(), task["id"]),
        )
        SV.log_change(
            conn, "tasks", task["id"], "processing_state", "needs_human", "idle",
            reason=(
                f"{VERSION}：Gate={gate_type} 仅完成 "
                f"{recovery.get('attempt_count')}/{recovery.get('max_attempts')} 次 Recovery，"
                f"尚未耗尽；撤销过早人工门禁，恢复自动检查 next_check_at={next_check}"
            ),
            actor="state_watchdog",
        )
        if old_action != action:
            SV.log_change(
                conn, "tasks", task["id"], "action", old_action, action,
                reason=f"{VERSION}：明确当前仍由自动 Gate Recovery 接管，不应显示成人工待办",
                actor="state_watchdog",
            )
        NS.upsert_notification(
            conn,
            dedupe_key=f"premature-human-gate-recovered:{task['id']}",
            kind="task_state_auto_recovered",
            severity="warning",
            title="过早人工门禁已自动恢复",
            body=(
                f"Task {task['id']} / Gate {gate_type} 尚未达到最大恢复次数："
                f"{recovery.get('attempt_count')}/{recovery.get('max_attempts')}；"
                f"已恢复自动检查，下一节点 {next_check}。"
            ),
            customer_id=task.get("customer_id"),
        )
        repaired.append({
            "task_id": task["id"],
            "gate_type": gate_type,
            "attempt_count": recovery.get("attempt_count"),
            "max_attempts": recovery.get("max_attempts"),
            "next_check_at": next_check,
        })
    return {
        "checked": len(rows),
        "repaired": repaired,
        "repaired_count": len(repaired),
        "preserved": preserved,
    }


def _release_due_deferred(conn, *, now: datetime.datetime) -> dict[str, Any]:
    rows = [dict(r) for r in conn.execute(
        """SELECT * FROM tasks
           WHERE status='open' AND processing_state='deferred'
           ORDER BY COALESCE(next_worker_at,due_date,updated_at),id"""
    ).fetchall()]
    released: list[str] = []
    future: list[dict[str, str]] = []
    ambiguous: list[str] = []
    current_s = now.strftime("%Y-%m-%d %H:%M:%S")
    for task in rows:
        # The business due_date is not a deferred retry deadline.
        release_at = _dt(task.get("next_worker_at"))
        if release_at and release_at > now:
            future.append({
                "task_id": task["id"],
                "release_at": release_at.strftime("%Y-%m-%d %H:%M:%S"),
            })
            continue
        if not release_at:
            ambiguous.append(task["id"])
            NS.upsert_notification(
                conn,
                dedupe_key=f"task-deferred-without-anchor:{task['id']}",
                kind="task_state_invariant",
                severity="warning",
                title="Deferred Task 缺少恢复时间",
                body=(
                    f"Task {task['id']} 处于 deferred，但没有有效 next_worker_at；"
                    "保持冻结，避免重复执行。"
                ),
                customer_id=task.get("customer_id"),
            )
            continue
        # A retry anchor may be consumed exactly once. If a downstream
        # worker puts the task back in deferred with the SAME expired anchor,
        # repeated watchdog scans must not release it forever. Preserve the
        # task and raise one actionable, deduplicated system incident.
        anchor_text = release_at.strftime("%Y-%m-%d %H:%M:%S")
        prior = conn.execute(
            """SELECT 1 FROM change_log
               WHERE entity='tasks' AND entity_id=?
                 AND field='processing_state' AND actor='state_watchdog'
                 AND reason LIKE ?
               LIMIT 1""",
            (task["id"], f"{VERSION}：deferred 已到期，自动释放回可执行队列；anchor={anchor_text}%"),
        ).fetchone()
        if prior:
            ambiguous.append(task["id"])
            NS.upsert_notification(
                conn,
                dedupe_key=f"task-deferred-reused-anchor:{task['id']}",
                kind="task_state_invariant",
                severity="error",
                title="延期任务重复使用已消费的恢复时间",
                body=(f"Task {task['id']} 已从 deferred 释放过相同恢复时间 "
                      f"{anchor_text}，但又回到 deferred。停止重复释放；"
                      "请检查跟进 Worker 的失败状态与下次重试时间。"),
                customer_id=task.get("customer_id"),
            )
            continue
        cur = conn.execute(
            """UPDATE tasks
               SET processing_state='idle',claimed_by=NULL,claimed_at=NULL,lease_until=NULL,
                   updated_at=?
               WHERE id=? AND status='open' AND processing_state='deferred'
                 AND NULLIF(next_worker_at,'') IS NOT NULL
                 AND next_worker_at<=?""",
            (current_s, task["id"], current_s),
        )
        if cur.rowcount != 1:
            continue
        SV.log_change(
            conn, "tasks", task["id"], "processing_state", "deferred", "idle",
            reason=(
                f"{VERSION}：deferred 已到期，自动释放回可执行队列；"
                f"anchor={release_at.strftime('%Y-%m-%d %H:%M:%S')}"
            ),
            actor="state_watchdog",
        )
        NS.resolve_notification(conn, f"task-deferred-without-anchor:{task['id']}")
        NS.resolve_notification(conn, f"task-deferred-reused-anchor:{task['id']}")
        released.append(task["id"])
    return {
        "checked": len(rows),
        "released": released,
        "released_count": len(released),
        "future": future,
        "ambiguous": ambiguous,
    }


def _reconcile_approval_bindings(conn) -> dict[str, Any]:
    rows = [dict(r) for r in conn.execute(
        """SELECT * FROM tasks
           WHERE status='open' AND processing_state='awaiting_approval'
           ORDER BY updated_at,id"""
    ).fetchall()]
    repaired: list[str] = []
    valid: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    for task in rows:
        outboxes = _active_outboxes(conn, task["id"])
        if len(outboxes) == 1:
            valid.append({"task_id": task["id"], "binding": outboxes[0]})
            NS.resolve_notification(conn, f"task-approval-binding:{task['id']}")
            continue
        if not outboxes:
            cur = conn.execute(
                """UPDATE tasks
                   SET processing_state='idle',claimed_by=NULL,claimed_at=NULL,lease_until=NULL,
                       updated_at=?
                   WHERE id=? AND status='open' AND processing_state='awaiting_approval'""",
                (now_str(), task["id"]),
            )
            if cur.rowcount == 1:
                SV.log_change(
                    conn, "tasks", task["id"], "processing_state", "awaiting_approval", "idle",
                    reason=(
                        f"{VERSION}：awaiting_approval 没有 active outbox binding，自动恢复为 idle；"
                        "不会自动创建、批准、排程或发送草稿"
                    ),
                    actor="state_watchdog",
                )
                NS.upsert_notification(
                    conn,
                    dedupe_key=f"task-approval-binding:{task['id']}",
                    kind="task_state_auto_recovered",
                    severity="warning",
                    title="审批 Task 已自动解除孤儿状态",
                    body=(
                        f"Task {task['id']} 标记 awaiting_approval，但没有 active Email/WhatsApp outbox；"
                        "已恢复为 idle，后续仍需正常人工审批。"
                    ),
                    customer_id=task.get("customer_id"),
                )
                repaired.append(task["id"])
            continue
        old_state = str(task.get("processing_state") or "")
        conn.execute(
            """UPDATE tasks
               SET processing_state='loop_frozen',claimed_by=NULL,claimed_at=NULL,lease_until=NULL,
                   next_worker_at=NULL,updated_at=?
               WHERE id=? AND status='open'""",
            (now_str(), task["id"]),
        )
        SV.log_change(
            conn, "tasks", task["id"], "processing_state", old_state, "loop_frozen",
            reason=f"{VERSION}：同一 Task 检测到多个 active outbox binding，技术冻结并等待诊断",
            actor="state_watchdog",
        )
        NS.upsert_notification(
            conn,
            dedupe_key=f"task-approval-binding:{task['id']}",
            kind="task_state_invariant",
            severity="error",
            title="同一 Task 存在多个 active outbox",
            body=(
                f"Task {task['id']} 同时绑定 {len(outboxes)} 个 active outbox；"
                "已技术冻结，禁止 Worker 继续。未取消、批准、排程或发送任何消息。"
            ),
            customer_id=task.get("customer_id"),
        )
        conflicts.append({"task_id": task["id"], "bindings": outboxes})
    return {
        "checked": len(rows),
        "valid": valid,
        "repaired": repaired,
        "repaired_count": len(repaired),
        "conflicts": conflicts,
    }


def _reconcile_specialist_approval_binding_gaps(conn) -> dict[str, Any]:
    """No specialist task may claim approval with no live reviewable draft.

    An uncertain transport is NEVER automatically rescheduled or recreated.
    The original outbox and audit remain unchanged for owner reconciliation.
    """
    rows=conn.execute(
        """SELECT * FROM tasks WHERE status='open'
           AND task_type IN ('lanjing_development_followup','no_reply_followup')
           AND processing_state IN ('awaiting_followup_approval','awaiting_approval')
           ORDER BY updated_at,id LIMIT 80""",
    ).fetchall()
    held=[]
    for raw in rows:
        task=dict(raw)
        # An uncertain/failed transport is NOT a draft to approve, even if
        # approval_status still says 'approved'. Preserve it for review.
        reviewable=conn.execute(
            """SELECT 1 FROM email_outbox WHERE task_id=?
               AND status IN ('draft','awaiting_approval','approved','scheduled','sending')
               UNION ALL SELECT 1 FROM whatsapp_outbox WHERE task_id=?
               AND status IN ('draft','awaiting_approval','approved','scheduled','sending')
               LIMIT 1""",
            (task["id"],task["id"]),
        ).fetchone()
        if reviewable:
            continue
        linked=conn.execute(
            """SELECT status FROM email_outbox WHERE task_id=?
               UNION ALL SELECT status FROM whatsapp_outbox WHERE task_id=?""",
            (task["id"],task["id"]),
        ).fetchall()
        statuses=sorted(set(str(r["status"] or "") for r in linked))
        reason=("delivery_uncertain" if any(
            x in {"delivery_unconfirmed","sending","sent_archive_failed"}
            for x in statuses) else "no_active_approval_draft")
        state=task["processing_state"]
        cur=conn.execute(
            """UPDATE tasks SET processing_state='needs_human',
               claimed_by=NULL,claimed_at=NULL,lease_until=NULL,
               next_worker_at=NULL,updated_at=?
               WHERE id=? AND status='open' AND processing_state=?""",
            (now_str(),task["id"],state),
        )
        if not cur.rowcount:
            continue
        SV.log_change(conn,"tasks",task["id"],"processing_state",state,"needs_human",
            reason=f"{VERSION}: specialist approval binding missing; {reason}; "
                   f"outbox statuses={','.join(statuses) or 'none'}; "
                   "manual verification required, no resend",
            actor="state_watchdog")
        NS.upsert_notification(
            conn,dedupe_key=f"specialist-approval-binding:{task['id']}",
            kind="task_state_invariant",severity="warning",
            title="跟进任务审批状态与邮件记录不一致",
            body=f"{task['id']} 缺少可审批草稿；历史状态："
                 f"{','.join(statuses) or '无邮件'}。已转人工核对；不会重新发送。",
            customer_id=task.get("customer_id"),
        )
        held.append({"task_id":task["id"],"reason":reason})
    return {"checked":len(rows),"held":held,"held_count":len(held)}


def _step_items(payload: dict[str, Any]) -> list[tuple[str, str, bool]]:
    out: list[tuple[str, str, bool]] = []
    for lane_name in ("result", "draft_result"):
        lane = payload.get(lane_name)
        if not isinstance(lane, dict):
            continue
        for item in lane.get("items") or []:
            if not isinstance(item, dict):
                continue
            task_id = str(item.get("id") or "").strip()
            transition = str((item.get("planned_action") or {}).get("action") or "").strip()
            execution = item.get("safe_write") or item.get("draft_mode") or {}
            # Capacity and Provider review are deliberate waiting decisions,
            # not failed Worker transitions eligible for loop freezing.
            action = str(execution.get("action") or "")
            generation_status = str(execution.get("generation_status") or "")
            block_reason = str(execution.get("block_reason") or "")
            if (
                action in {"provider_paused", "draft_not_allowed"}
                or (
                    action == "draft_blocked"
                    and (
                        generation_status in {"blocked", "needs_review", "approval_cap_reached"}
                        or block_reason.startswith("approval_cap_reached:")
                    )
                )
            ):
                continue
            executed = bool(execution.get("executed"))
            if task_id and transition:
                out.append((task_id, transition, executed))
    return out


def _sent_transport_bindings(conn) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    email_rows = conn.execute(
        """SELECT e.*,t.status task_status,t.processing_state task_processing_state
           FROM email_outbox e JOIN tasks t ON t.id=e.task_id
           WHERE t.status='open' AND e.status IN ('sent','sent_archive_failed')
           ORDER BY COALESCE(e.sent_at,e.updated_at,e.created_at),e.id"""
    ).fetchall()
    for raw in email_rows:
        row = dict(raw)
        grouped[str(row["task_id"])].append({"channel": "email", "row": row})
    wa_rows = conn.execute(
        """SELECT w.*,t.status task_status,t.processing_state task_processing_state
           FROM whatsapp_outbox w JOIN tasks t ON t.id=w.task_id
           WHERE t.status='open' AND w.status='sent'
           ORDER BY COALESCE(w.executed_at,w.updated_at,w.created_at),w.id"""
    ).fetchall()
    for raw in wa_rows:
        row = dict(raw)
        grouped[str(row["task_id"])].append({"channel": "whatsapp", "row": row})
    return grouped


def _reconcile_sent_task_bindings(conn) -> dict[str, Any]:
    """Close Task drift from already-sent transport facts; never dispatch anything."""
    import email_result_service as ERS
    import inbound_reply_task_service as IRT
    import opportunity_signal_service as OSS
    import task_completion_service as TCS
    import whatsapp_result_sync as WRS

    repaired: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    grouped = _sent_transport_bindings(conn)
    for task_id, bindings in grouped.items():
        task_row = conn.execute(
            "SELECT * FROM tasks WHERE id=? AND status='open'", (task_id,)
        ).fetchone()
        if not task_row:
            continue
        task = dict(task_row)
        if len(bindings) != 1:
            old_state = str(task.get("processing_state") or "")
            conn.execute(
                """UPDATE tasks SET processing_state='loop_frozen',claimed_by=NULL,claimed_at=NULL,
                   lease_until=NULL,next_worker_at=NULL,updated_at=? WHERE id=? AND status='open'""",
                (now_str(), task_id),
            )
            SV.log_change(
                conn, "tasks", task_id, "processing_state", old_state, "loop_frozen",
                reason=(
                    f"{VERSION}：open Task 同时检测到 {len(bindings)} 个已发送 transport binding；"
                    "发送事实已发生但无法唯一确定 canonical transport，技术冻结避免重复生成后续分支"
                ),
                actor="state_watchdog",
            )
            NS.upsert_notification(
                conn,
                dedupe_key=f"task-sent-binding-conflict:{task_id}",
                kind="task_state_invariant",
                severity="error",
                title="已发送 Task 存在多个 transport binding",
                body=(
                    f"Task {task_id} 已有 {len(bindings)} 个 sent transport 记录但仍为 open。"
                    "已技术冻结；不会重发、取消或新建外发。"
                ),
                customer_id=task.get("customer_id"),
            )
            conflicts.append({"task_id": task_id, "bindings": bindings})
            continue

        binding = bindings[0]
        channel = binding["channel"]
        row = binding["row"]
        if channel == "email":
            sent_at = str(row.get("sent_at") or row.get("updated_at") or row.get("created_at") or now_str())
            event_pointer = str(row.get("crm_event_id") or "").strip() or None
            if event_pointer:
                conn.execute(
                    "UPDATE tasks SET sent_event_id=COALESCE(sent_event_id,?) WHERE id=?",
                    (event_pointer, task_id),
                )
            result = TCS.complete_send_task(
                conn,
                task_id,
                create_event=True,
                sent_at=sent_at,
                channel="email",
                event_type=ERS._event_type(conn, row["customer_id"]),
                subject=row.get("subject"),
                body=row.get("body_text") or row.get("body_html"),
                contact_id=row.get("contact_id"),
                update_status=ERS._email_status_after_send(conn, row["customer_id"]),
                message_id=row.get("smtp_message_id"),
                attachments=ERS._attachments(row),
                outcome=(
                    "P2-02 自愈：SMTP 已发送但 CRM Task 未完成"
                    if row.get("status") == "sent"
                    else "P2-02 自愈：SMTP 已发送；Sent 归档失败"
                ),
                source="P2-02 sent invariant recovery",
                actor="state_watchdog",
            )
            event_id = result.get("event_id")
            if event_id and not event_pointer:
                conn.execute(
                    "UPDATE email_outbox SET crm_event_id=COALESCE(crm_event_id,?),updated_at=? WHERE id=?",
                    (event_id, now_str(), row["id"]),
                )
            source_ref_id = row["id"]
        else:
            sent_at = str(row.get("executed_at") or row.get("updated_at") or row.get("created_at") or now_str())
            event_pointer = str(row.get("sent_event_id") or "").strip() or None
            if event_pointer:
                conn.execute(
                    "UPDATE tasks SET sent_event_id=COALESCE(sent_event_id,?) WHERE id=?",
                    (event_pointer, task_id),
                )
            result = TCS.complete_send_task(
                conn,
                task_id,
                create_event=True,
                sent_at=sent_at,
                channel="whatsapp",
                event_type="跟进",
                subject="WhatsApp 定时发送",
                body=row.get("message"),
                contact_id=row.get("contact_id"),
                update_status=WRS._customer_status_after_wa(conn, row["customer_id"]),
                message_id=row.get("bridge_task_id"),
                source="P2-02 sent invariant recovery",
                actor="state_watchdog",
            )
            event_id = result.get("event_id")
            if event_id and not event_pointer:
                conn.execute(
                    "UPDATE whatsapp_outbox SET sent_event_id=COALESCE(sent_event_id,?),updated_at=? WHERE id=?",
                    (event_id, now_str(), row["id"]),
                )
            source_ref_id = row["id"]

        if event_id:
            IRT.close_reply_review_tasks_after_outbound(
                conn,
                row["customer_id"],
                outbound_event_id=event_id,
                outbound_at_bj=sent_at,
                opportunity_id=IRT.opportunity_id_for_task(
                    conn, task_id, customer_id=row["customer_id"]
                ),
                actor="state_watchdog",
            )
        OSS.on_outbound_sent(
            conn,
            task_id=task_id,
            customer_id=row["customer_id"],
            event_id=event_id,
            sent_at=sent_at,
            channel=channel,
            source_ref_id=source_ref_id,
            reply_to_inbound_id=(row.get("reply_to_inbound_id") if channel == "email" else None),
            actor="state_watchdog",
        )
        NS.resolve_notification(conn, f"task-sent-binding-conflict:{task_id}")
        repaired.append({
            "task_id": task_id,
            "channel": channel,
            "outbox_id": row["id"],
            "event_id": event_id,
            "next_task_id": result.get("next_task_id"),
        })
    return {
        "checked_tasks": len(grouped),
        "repaired": repaired,
        "repaired_count": len(repaired),
        "conflicts": conflicts,
        "conflict_count": len(conflicts),
    }


def _legacy_followup_channel_is_now_recoverable(conn, task: dict[str, Any], transition: str) -> bool:
    """Let a legacy follow-up retry when direct outbound evidence resolves its channel.

    P2-02 may be deployed after many historical ambiguous_channel failures.  Those
    failures must not freeze a Task before the new evidence-based channel resolver
    gets one chance to run.
    """
    if transition != "would_prepare_followup_draft":
        return False
    customer_id = str(task.get("customer_id") or "").strip()
    if not customer_id:
        return False
    for event_id in (task.get("source_event_id"), task.get("event_id")):
        eid = str(event_id or "").strip()
        if not eid:
            continue
        row = conn.execute(
            """SELECT channel,direction FROM events
               WHERE id=? AND customer_id=? LIMIT 1""",
            (eid, customer_id),
        ).fetchone()
        if (
            row
            and str(row["direction"] or "").lower() == "out"
            and str(row["channel"] or "").lower() == "email"
        ):
            return True
    return False


def _obsolete_transition_for_current_policy(task: dict[str, Any], transition: str) -> str | None:
    """Ignore historical loop fingerprints after an explicit channel-policy change."""
    transition_channel = {
        "would_prepare_followup_draft": "email",
        "would_prepare_followup_whatsapp_draft": "whatsapp",
    }.get(str(transition or "").strip())
    if not transition_channel:
        return None
    raw = task.get("policy_json")
    try:
        policy = raw if isinstance(raw, dict) else json.loads(str(raw or "{}"))
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(policy, dict):
        return None
    current_channel = str(policy.get("channel") or "").strip().lower()
    if current_channel not in {"email", "whatsapp"}:
        return None
    if current_channel == transition_channel:
        return None
    return f"task_policy_now_routes_{current_channel}"


def _freeze_repeated_no_progress(conn, *, now: datetime.datetime) -> dict[str, Any]:
    cutoff = (now - datetime.timedelta(minutes=REPEAT_WINDOW_MINUTES)).strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        """SELECT result_json,finished_at FROM worker_orchestrator_steps
           WHERE step_name='general_task_worker' AND status='completed'
             AND COALESCE(finished_at,updated_at)>=?
           ORDER BY COALESCE(finished_at,updated_at) DESC,id DESC
           LIMIT 100""",
        (cutoff,),
    ).fetchall()
    counts: dict[tuple[str, str], int] = defaultdict(int)
    successes: set[tuple[str, str]] = set()
    for row in rows:
        try:
            payload = json.loads(row["result_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        for task_id, transition, executed in _step_items(payload):
            key = (task_id, transition)
            if executed:
                successes.add(key)
            else:
                counts[key] += 1
    frozen: list[dict[str, Any]] = []
    recoverable_skips: list[dict[str, Any]] = []
    for (task_id, transition), count in counts.items():
        if count < REPEAT_THRESHOLD or (task_id, transition) in successes:
            continue
        row = conn.execute(
            "SELECT * FROM tasks WHERE id=? AND status='open'", (task_id,)
        ).fetchone()
        if not row:
            continue
        task = dict(row)
        state = str(task.get("processing_state") or "")
        if state in {
            "needs_human", "awaiting_approval", "loop_frozen",
            "awaiting_capacity", "awaiting_email_approval",
            "awaiting_followup_approval", "awaiting_sent_followup_review",
            "awaiting_scheduled_send", "research_paused_no_new_evidence",
        }:
            continue
        obsolete_reason = _obsolete_transition_for_current_policy(task, transition)
        if obsolete_reason:
            NS.resolve_notification(conn, f"worker-transition-loop:{task_id}:{transition}")
            recoverable_skips.append({
                "task_id": task_id,
                "transition": transition,
                "count": count,
                "reason": obsolete_reason,
            })
            continue
        if _legacy_followup_channel_is_now_recoverable(conn, task, transition):
            recoverable_skips.append({
                "task_id": task_id,
                "transition": transition,
                "count": count,
                "reason": "linked_outbound_email_event_now_resolves_legacy_channel",
            })
            continue
        conn.execute(
            """UPDATE tasks
               SET processing_state='loop_frozen',claimed_by=NULL,claimed_at=NULL,lease_until=NULL,
                   next_worker_at=NULL,updated_at=?
               WHERE id=? AND status='open'""",
            (now_str(), task_id),
        )
        SV.log_change(
            conn, "tasks", task_id, "processing_state", state, "loop_frozen",
            reason=(
                f"{VERSION}：{REPEAT_WINDOW_MINUTES}分钟内同一 transition={transition} "
                f"无进展重复 {count} 次，自动技术冻结并等待诊断"
            ),
            actor="state_watchdog",
        )
        notice = NS.upsert_notification(
            conn,
            dedupe_key=f"worker-transition-loop:{task_id}:{transition}",
            kind="worker_transition_loop",
            severity="warning",
            title="Worker 重复执行已自动冻结",
            body=(
                f"Task {task_id} 在 {REPEAT_WINDOW_MINUTES} 分钟内重复 transition={transition} "
                f"共 {count} 次且无成功进展；已设为 loop_frozen，后续 Worker 不再 claim。"
            ),
            customer_id=task.get("customer_id"),
        )
        frozen.append({
            "task_id": task_id,
            "transition": transition,
            "count": count,
            "notification_id": notice.get("id"),
        })
    return {
        "window_minutes": REPEAT_WINDOW_MINUTES,
        "threshold": REPEAT_THRESHOLD,
        "frozen": frozen,
        "frozen_count": len(frozen),
        "recoverable_skips": recoverable_skips,
    }


def _alert_state_churn(conn, *, now: datetime.datetime) -> dict[str, Any]:
    """Detect repeated deferred/idle changes even when Worker step logs are quiet."""
    cutoff = (now - datetime.timedelta(minutes=REPEAT_WINDOW_MINUTES)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    rows = conn.execute(
        """SELECT entity_id,
                  SUM(CASE WHEN old_value='deferred' AND new_value='idle'
                           THEN 1 ELSE 0 END) AS releases,
                  SUM(CASE WHEN old_value='idle' AND new_value='deferred'
                           THEN 1 ELSE 0 END) AS deferrals,
                  MAX(changed_at) AS last_change
           FROM change_log
           WHERE entity='tasks' AND field='processing_state'
             AND changed_at>=?
             AND ((old_value='deferred' AND new_value='idle')
               OR (old_value='idle' AND new_value='deferred'))
           GROUP BY entity_id""",
        (cutoff,),
    ).fetchall()
    detected = []
    active_keys = set()
    for raw in rows:
        releases, deferrals = int(raw["releases"] or 0), int(raw["deferrals"] or 0)
        # Deferrals may not be individually logged; repeated releases alone
        # establish that the task has cycled through deferred repeatedly.
        if releases < STATE_CHURN_THRESHOLD and min(releases, deferrals) < STATE_CHURN_THRESHOLD:
            continue
        task_id = raw["entity_id"]
        task = conn.execute(
            "SELECT customer_id,status FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
        if not task or task["status"] != "open":
            continue
        key = f"task-state-churn:{task_id}"
        active_keys.add(key)
        existing = conn.execute(
            "SELECT is_resolved FROM crm_notifications WHERE dedupe_key=?", (key,)
        ).fetchone()
        if not existing or existing["is_resolved"]:
            NS.upsert_notification(
                conn, dedupe_key=key, kind="task_state_churn",
                severity="error", title="任务状态反复切换，疑似调度循环",
                body=(
                    f"Task {task_id} 在 {REPEAT_WINDOW_MINUTES} 分钟内发生 "
                    f"deferred→idle {releases} 次、idle→deferred {deferrals} 次；"
                    f"最后一次 {raw['last_change']}。请检查 next_worker_at 与 Worker 进度。"
                    "此告警不代表有效业务产出，也不会触发对外发送。"
                ),
                customer_id=task["customer_id"],
            )
        detected.append({"task_id": task_id, "releases": releases,
                         "deferrals": deferrals, "last_change": raw["last_change"]})
    for notice in conn.execute(
        """SELECT dedupe_key FROM crm_notifications
           WHERE kind='task_state_churn' AND is_resolved=0"""
    ).fetchall():
        if notice["dedupe_key"] not in active_keys:
            NS.resolve_notification(conn, notice["dedupe_key"])
    return {"window_minutes": REPEAT_WINDOW_MINUTES,
            "threshold": STATE_CHURN_THRESHOLD, "detected": detected,
            "detected_count": len(detected)}


def _resolve_recovered_transition_loop_alerts(conn) -> dict[str, Any]:
    """A historic freeze notice is active only while its exact task is frozen.

    Preserve the notification for audit. A later genuine re-freeze uses the
    same stable key and may reopen it through the normal watchdog.
    """
    prefix="worker-transition-loop:"
    rows=conn.execute(
        """SELECT dedupe_key FROM crm_notifications
           WHERE kind='worker_transition_loop' AND is_resolved=0
             AND dedupe_key LIKE 'worker-transition-loop:%'"""
    ).fetchall()
    resolved=0
    missing=0
    for record in rows:
        key=str(record["dedupe_key"])
        parts=key[len(prefix):].split(":",1)
        if len(parts)!=2 or not parts[0] or not parts[1]:
            continue
        task=conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id=?",
            (parts[0],),
        ).fetchone()
        if not task:
            missing+=1
            continue
        if task["status"]=="open" and task["processing_state"]=="loop_frozen":
            continue
        resolved+=int(NS.resolve_notification(conn,key))
    return {"checked":len(rows),"resolved":resolved,"missing_task":missing}


def reconcile(conn, *, now: datetime.datetime | None = None) -> dict[str, Any]:
    current = now or datetime.datetime.now()
    state_churn = _alert_state_churn(conn, now=current)
    sent_bindings = _reconcile_sent_task_bindings(conn)
    premature_human_gates = _reconcile_pre_exhausted_human_gates(conn, now=current)
    deferred = _release_due_deferred(conn, now=current)
    approvals = _reconcile_approval_bindings(conn)
    specialist_approvals = _reconcile_specialist_approval_binding_gaps(conn)
    loops = _freeze_repeated_no_progress(conn, now=current)
    import frozen_followup_recovery_service as FOLLOWUP_RECOVERY
    gradual_followup_recovery = FOLLOWUP_RECOVERY.autonomous_recover(
        conn, now=current
    )
    legacy_review_recovery = FOLLOWUP_RECOVERY.recover_legacy_review_holds(
        conn, now=current
    )
    recovered_loop_alerts = _resolve_recovered_transition_loop_alerts(conn)
    return {
        "version": VERSION,
        "sent_task_bindings": sent_bindings,
        "premature_human_gates": premature_human_gates,
        "deferred": deferred,
        "approval_bindings": approvals,
        "specialist_approval_bindings": specialist_approvals,
        "transition_loops": loops,
        "recovered_loop_alerts": recovered_loop_alerts,
        "state_churn": state_churn,
        "gradual_followup_recovery": gradual_followup_recovery,
        "legacy_review_recovery": legacy_review_recovery,
        "approved": False,
        "scheduled": False,
        "sent": False,
    }
