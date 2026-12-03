"""P4 Agent Gate metadata attached to existing CRM Tasks.

This module models why a Task is blocked. It does not create Tasks, send,
approve, schedule, research, or recover anything by itself.
"""
from __future__ import annotations

import hashlib
import datetime
import json
import re
from typing import Any

from db import get_conn, now_str
import services as SV

GATE_TYPES = (
    "no_valid_email",
    "no_confirmed_whatsapp",
    "no_contact",
    "ambiguous_identity",
    "no_timezone",
    "provider_failure",
    "website_unavailable",
    "repeated_research_exhausted",
)
GATE_STATUSES = ("open", "resolved", "superseded")
RECOVERY_SCHEDULE_VERSION = "gate-recovery-v1"
RECOVERY_MAX_ATTEMPTS = 3
RECOVERY_DELAYS_DAYS = {1: 7, 2: 30}


RECOVERY_HINTS = {
    "no_valid_email": "重新核验现有邮箱或找到新的官方可验证邮箱；核验通过后再退出 Gate。",
    "no_confirmed_whatsapp": "仅在已有号码通过 WhatsApp existence/identity 核验后退出 Gate。",
    "no_contact": "补充研究并取得至少一个可验证联系人；不要猜邮箱或手机号。",
    "ambiguous_identity": "用独立证据唯一确认联系人/WhatsApp/公司主体映射后再继续。",
    "no_timezone": "补齐客户国家/时区证据并重新计算安全联系时间。",
    "provider_failure": "等待真实 AI Provider 恢复并取得有效结果；禁止模板降级替代。",
    "website_unavailable": "稍后重试官方站点或使用其他第一方/可靠来源；不要把暂时不可访问当无联系人。",
    "repeated_research_exhausted": "停止重复研究，转人工判断或后续低频恢复周期。",
}


class GateError(ValueError):
    pass


def contract() -> dict[str, Any]:
    return {
        "gate_types": list(GATE_TYPES),
        "statuses": list(GATE_STATUSES),
        "one_open_gate_per_task": True,
        "send_authority": False,
        "recovery_hints": dict(RECOVERY_HINTS),
        "recovery_schedule": {
            "version": RECOVERY_SCHEDULE_VERSION,
            "attempt_count_semantics": "completed_recovery_checks",
            "max_attempts": RECOVERY_MAX_ATTEMPTS,
            "initial_check": "immediate",
            "after_attempt_1_days": RECOVERY_DELAYS_DAYS[1],
            "after_attempt_2_days": RECOVERY_DELAYS_DAYS[2],
            "after_attempt_3": "exhausted",
        },
    }


def _gate_id(task_id: str, gate_type: str, entered_at: str) -> str:
    raw = f"{task_id}|{gate_type}|{entered_at}".encode("utf-8")
    return "GAT-" + hashlib.sha256(raw).hexdigest()[:20]


def _unique_gate_id(conn, task_id: str, gate_type: str, entered_at: str, *, repository=None) -> str:
    """Keep deterministic IDs while allowing resolve+reopen within one second."""
    candidate = _gate_id(task_id, gate_type, entered_at)
    def exists(gid):
        if repository is not None:return repository.gate_row(gid) is not None
        return conn.execute("SELECT 1 FROM task_gates WHERE id=?", (gid,)).fetchone() is not None
    if not exists(candidate):
        return candidate
    counter = 2
    while True:
        candidate = _gate_id(
            task_id, gate_type, f"{entered_at}|{counter}"
        )
        if not exists(candidate):
            return candidate
        counter += 1


def _json(value: dict | None) -> str:
    return json.dumps(value or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _parse_dt(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(str(value)[:19])
    except (TypeError, ValueError):
        return None


def _fmt_dt(value: datetime.datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _effective_schedule(gate: dict) -> dict[str, Any]:
    attempts = int(gate.get("attempt_count") or 0)
    stored_max = gate.get("max_attempts")
    try:
        stored_max = int(stored_max) if stored_max is not None else None
    except (TypeError, ValueError):
        stored_max = None
    initialized = (
        str(gate.get("schedule_version") or "") == RECOVERY_SCHEDULE_VERSION
        and stored_max == RECOVERY_MAX_ATTEMPTS
        and (
            bool(gate.get("next_check_at"))
            or attempts >= RECOVERY_MAX_ATTEMPTS
            or str(gate.get("status") or "") != "open"
        )
    )
    return {
        "attempt_count": attempts,
        "max_attempts": RECOVERY_MAX_ATTEMPTS,
        "initialized": initialized,
    }


def recovery_state(gate: dict, *, now: datetime.datetime | None = None) -> dict[str, Any]:
    current = now or datetime.datetime.now()
    schedule = _effective_schedule(gate)
    attempts = schedule["attempt_count"]
    status = str(gate.get("status") or "")
    if status != "open":
        return {
            **schedule,
            "state": "inactive",
            "due": False,
            "next_check_at": None,
            "exhausted": False,
        }
    if attempts >= RECOVERY_MAX_ATTEMPTS:
        return {
            **schedule,
            "state": "exhausted",
            "due": False,
            "next_check_at": None,
            "exhausted": True,
        }

    next_check = _parse_dt(gate.get("next_check_at"))
    if next_check is None:
        next_check = _parse_dt(gate.get("entered_at")) or current
    due = next_check <= current
    return {
        **schedule,
        "state": "due" if due else "scheduled",
        "due": due,
        "next_check_at": _fmt_dt(next_check),
        "exhausted": False,
    }


def initialize_recovery_schedule(
    conn, task_id: str, *, actor: str = "gate_recovery",
) -> dict | None:
    gate = current_gate(conn, task_id)
    if not gate:
        return None
    state = recovery_state(gate)
    if state["initialized"]:
        return gate
    now = now_str()
    next_check = gate.get("next_check_at") or gate.get("entered_at") or now
    conn.execute(
        """UPDATE task_gates
           SET schedule_version=?,attempt_count=0,max_attempts=?,
               next_check_at=?,last_recovery_at=NULL,last_result=NULL,
               exhausted_at=NULL,updated_at=?
           WHERE id=? AND status='open'""",
        (
            RECOVERY_SCHEDULE_VERSION, RECOVERY_MAX_ATTEMPTS,
            next_check, now, gate["id"],
        ),
    )
    SV.log_change(
        conn, "task_gates", gate["id"], "recovery_schedule",
        "legacy_or_uninitialized",
        f"{RECOVERY_SCHEDULE_VERSION}:immediate,7d,30d,max3",
        reason="P4.2 初始化 Gate Recovery Schedule；未执行 Recovery",
        actor=actor,
    )
    return _decode(conn.execute(
        "SELECT * FROM task_gates WHERE id=?", (gate["id"],)
    ).fetchone())


def record_recovery_check(
    conn,
    task_id: str,
    *,
    result: str = "still_blocked",
    checked_at: str | None = None,
    actor: str = "gate_recovery",
) -> dict[str, Any]:
    gate = current_gate(conn, task_id)
    if not gate:
        raise GateError(f"open gate not found for task: {task_id}")
    gate = initialize_recovery_schedule(conn, task_id, actor=actor) or gate
    checked = _parse_dt(checked_at) if checked_at else datetime.datetime.now()
    if checked is None:
        raise GateError(f"invalid checked_at: {checked_at}")
    state = recovery_state(gate, now=checked)
    if state["state"] == "exhausted":
        return {"advanced": False, "reason": "already_exhausted", "gate": gate, "recovery": state}
    if not state["due"]:
        return {"advanced": False, "reason": "not_due", "gate": gate, "recovery": state}

    old_attempts = int(gate.get("attempt_count") or 0)
    new_attempts = old_attempts + 1
    checked_s = _fmt_dt(checked)
    next_check_at = None
    exhausted_at = None
    if new_attempts == 1:
        next_check_at = _fmt_dt(checked + datetime.timedelta(days=RECOVERY_DELAYS_DAYS[1]))
    elif new_attempts == 2:
        next_check_at = _fmt_dt(checked + datetime.timedelta(days=RECOVERY_DELAYS_DAYS[2]))
    else:
        exhausted_at = checked_s

    conn.execute(
        """UPDATE task_gates
           SET attempt_count=?,max_attempts=?,schedule_version=?,
               last_recovery_at=?,last_checked_at=?,last_result=?,
               next_check_at=?,exhausted_at=?,updated_at=?
           WHERE id=? AND status='open'""",
        (
            new_attempts, RECOVERY_MAX_ATTEMPTS, RECOVERY_SCHEDULE_VERSION,
            checked_s, checked_s, result,
            next_check_at, exhausted_at, checked_s, gate["id"],
        ),
    )
    updated = _decode(conn.execute(
        "SELECT * FROM task_gates WHERE id=?", (gate["id"],)
    ).fetchone())
    SV.log_change(
        conn, "task_gates", gate["id"], "attempt_count",
        old_attempts, new_attempts,
        reason=(
            f"P4.2 Gate Recovery check={result}；"
            + (
                f"下次 {next_check_at}"
                if next_check_at
                else "已达到最多3次，停止自动 Recovery"
            )
        ),
        actor=actor,
    )
    return {
        "advanced": True,
        "reason": "scheduled_next" if next_check_at else "exhausted",
        "gate": updated,
        "recovery": recovery_state(updated, now=checked),
    }


def recovery_queue_preview(
    *, now: datetime.datetime | None = None, limit: int = 500,
) -> dict[str, Any]:
    conn = get_conn()
    try:
        current = now or datetime.datetime.now()
        rows = [
            _decode(r) for r in conn.execute(
                """SELECT g.*,c.name customer_name,t.action task_action,
                          t.processing_state,t.task_type
                   FROM task_gates g
                   JOIN tasks t ON t.id=g.task_id
                   JOIN customers c ON c.id=g.customer_id
                   WHERE g.status='open'
                   ORDER BY COALESCE(g.next_check_at,g.entered_at),g.id
                   LIMIT ?""",
                (max(1, min(int(limit or 500), 2000)),),
            )
        ]
        items = []
        for gate in rows:
            rec = recovery_state(gate, now=current)
            items.append({
                "gate_id": gate["id"],
                "task_id": gate["task_id"],
                "customer_id": gate["customer_id"],
                "customer_name": gate.get("customer_name"),
                "gate_type": gate["gate_type"],
                "gate_source": gate["gate_source"],
                "recovery_hint": gate.get("recovery_hint"),
                "recovery": rec,
            })
        return {
            "schedule_version": RECOVERY_SCHEDULE_VERSION,
            "checked_at": _fmt_dt(current),
            "count": len(items),
            "due": sum(1 for x in items if x["recovery"]["state"] == "due"),
            "scheduled": sum(1 for x in items if x["recovery"]["state"] == "scheduled"),
            "exhausted": sum(1 for x in items if x["recovery"]["state"] == "exhausted"),
            "needs_initialization": sum(1 for x in items if not x["recovery"]["initialized"]),
            "items": items,
        }
    finally:
        conn.close()


def _decode(row) -> dict | None:
    if not row:
        return None
    d = dict(row)
    try:
        d["evidence"] = json.loads(d.get("evidence_json") or "{}")
    except Exception:
        d["evidence"] = {}
    try:
        d["recovery"] = recovery_state(d)
    except Exception:
        d["recovery"] = None
    return d


def current_gate(conn, task_id: str) -> dict | None:
    return _decode(conn.execute(
        """SELECT * FROM task_gates WHERE task_id=? AND status='open'
           ORDER BY entered_at DESC,id DESC LIMIT 1""",
        (task_id,),
    ).fetchone())


def upsert_gate(
    conn,
    *,
    task_id: str,
    gate_type: str,
    gate_source: str,
    evidence: dict | None = None,
    recovery_hint: str | None = None,
    attempt_count: int | None = None,
    max_attempts: int | None = None,
    actor: str = "system",
    repository=None,
) -> dict:
    gate_type = str(gate_type or "").strip()
    if gate_type not in GATE_TYPES:
        raise GateError(f"unsupported gate_type: {gate_type}")
    if repository is not None and repository.conn is not conn:
        raise ValueError("Task gate repository connection mismatch")
    task = repository.gate_task(task_id) if repository is not None else conn.execute(
        "SELECT id,customer_id,status FROM tasks WHERE id=?",
        (task_id,),
    ).fetchone()
    if not task:
        raise GateError(f"task not found: {task_id}")

    now = now_str()
    current = _decode(repository.open_gate(task_id)) if repository is not None else current_gate(conn, task_id)
    # P4.2: Gate attempts mean completed Gate Recovery checks only.
    # Caller/task/provider retry counters belong in evidence_json and must not
    # advance the Recovery Schedule.
    attempts = 0
    max_tries = RECOVERY_MAX_ATTEMPTS
    hint = recovery_hint or RECOVERY_HINTS[gate_type]
    evidence_json = _json(evidence)

    if current and current["gate_type"] == gate_type:
        if repository is not None:
            repository.refresh_gate(current["id"],gate_source,evidence_json,now,hint)
            return _decode(repository.gate_row(current["id"]))
        conn.execute(
            """UPDATE task_gates
               SET gate_source=?,evidence_json=?,last_checked_at=?,recovery_hint=?,
                   updated_at=?
               WHERE id=?""",
            (
                gate_source, evidence_json, now, hint,
                now, current["id"],
            ),
        )
        return _decode(conn.execute(
            "SELECT * FROM task_gates WHERE id=?", (current["id"],)
        ).fetchone())

    if current:
        if repository is not None:
            repository.supersede_gate(current["id"],now,gate_type)
            repository.audit_gate(current["id"],"open","superseded",f"P4 Gate 被新 Gate {gate_type} 取代",actor)
        else:
            conn.execute(
                """UPDATE task_gates SET status='superseded',resolved_at=?,
                          resolution_reason=?,updated_at=? WHERE id=? AND status='open'""",
                (now, f"superseded_by:{gate_type}", now, current["id"]),
            )
            SV.log_change(
                conn, "task_gates", current["id"], "status", "open", "superseded",
                reason=f"P4 Gate 被新 Gate {gate_type} 取代", actor=actor,
            )

    gid = _unique_gate_id(conn, task_id, gate_type, now, repository=repository)
    fields=(gid,task_id,task["customer_id"],gate_type,gate_source,evidence_json,now,now,hint,attempts,max_tries,
        RECOVERY_SCHEDULE_VERSION,now,now,now)
    if repository is not None:
        repository.insert_gate(fields)
        repository.audit_gate(gid,None,"open",f"P4 Gate 建立：{gate_type} / {gate_source}",actor)
        return _decode(repository.gate_row(gid))
    conn.execute(
        """INSERT INTO task_gates(
             id,task_id,customer_id,gate_type,gate_source,evidence_json,
             entered_at,last_checked_at,recovery_hint,attempt_count,max_attempts,
             schedule_version,next_check_at,last_recovery_at,last_result,exhausted_at,
             status,created_at,updated_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,NULL,'open',?,?)""",
        (
            gid, task_id, task["customer_id"], gate_type, gate_source,
            evidence_json, now, now, hint, attempts, max_tries,
            RECOVERY_SCHEDULE_VERSION, now, now, now,
        ),
    )
    SV.log_change(
        conn, "task_gates", gid, "status", None, "open",
        reason=f"P4 Gate 建立：{gate_type} / {gate_source}", actor=actor,
    )
    return _decode(conn.execute(
        "SELECT * FROM task_gates WHERE id=?", (gid,)
    ).fetchone())


def resolve_gate(
    conn, task_id: str, *, reason: str, actor: str = "system",
) -> dict | None:
    current = current_gate(conn, task_id)
    if not current:
        return None
    now = now_str()
    conn.execute(
        """UPDATE task_gates SET status='resolved',resolved_at=?,
                  resolution_reason=?,last_checked_at=?,updated_at=?
           WHERE id=? AND status='open'""",
        (now, reason, now, now, current["id"]),
    )
    SV.log_change(
        conn, "task_gates", current["id"], "status", "open", "resolved",
        reason=reason, actor=actor,
    )
    return _decode(conn.execute(
        "SELECT * FROM task_gates WHERE id=?", (current["id"],)
    ).fetchone())


def classify_reason(
    reason: str | None,
    *,
    channel: str | None = None,
    failure_kind: str | None = None,
    attempts: int | None = None,
    max_attempts: int | None = None,
) -> str | None:
    text = str(reason or "").strip().lower()
    fkind = str(failure_kind or "").strip().lower()
    ch = str(channel or "").strip().lower()

    if fkind in {"provider_error", "provider_unavailable"} or "provider" in text:
        return "provider_failure"
    if any(x in text for x in ("ambiguous", "歧义", "无法唯一", "主体不一致", "身份")):
        return "ambiguous_identity"
    if any(x in text for x in ("timezone", "time zone", "时区", "无法计算安全发送时间")):
        return "no_timezone"
    if any(x in text for x in ("website unavailable", "website_unavailable", "官网不可用", "网站不可用", "官网无法访问")):
        return "website_unavailable"
    if (
        max_attempts is not None and max_attempts > 0
        and attempts is not None and attempts >= max_attempts
    ) or any(x in text for x in ("research exhausted", "重复研究已耗尽", "达到研究上限")):
        return "repeated_research_exhausted"
    if any(x in text for x in ("没有可用联系人", "无可用联系人", "no contact", "no_new_contact")):
        return "no_contact"
    # Email is the primary first-touch channel in the current Agent flow.
    # When one reason states both "email invalid" and "WhatsApp unconfirmed",
    # model the primary blocker as no_valid_email and keep the WA gap in evidence.
    if ch == "email" or "邮箱" in text or "email" in text or "mx" in text:
        if any(x in text for x in ("没有通过", "无有效", "无可发", "no valid", "mx", "退信", "禁发")):
            return "no_valid_email"
    if ch == "whatsapp" or "whatsapp" in text:
        if any(x in text for x in ("未确认", "没有已确认", "not registered", "not confirmed", "无已确认")):
            return "no_confirmed_whatsapp"
    if "所有已确认联系人" in str(reason or ""):
        return "no_valid_email"
    return None


def _legacy_gate_reason(task: dict) -> str:
    note = str(task.get("note") or "")
    match = re.search(r"(?m)^原因[：:]\s*(.+)$", note)
    if match:
        return match.group(1).strip()
    return " ".join(str(task.get(k) or "") for k in ("action", "note")).strip()


def infer_task_gate(task: dict) -> dict | None:
    if str(task.get("status") or "") != "open":
        return None
    text = _legacy_gate_reason(task)
    attempts = int(task.get("attempt_index") or 0)
    max_attempts = task.get("max_attempts")
    try:
        max_attempts = int(max_attempts) if max_attempts is not None else None
    except Exception:
        max_attempts = None

    source = "legacy_needs_human" if task.get("processing_state") == "needs_human" else "structured_wait"
    gate_type = classify_reason(
        text,
        attempts=attempts,
        max_attempts=max_attempts,
    )
    if not gate_type and ":initial-provider-wait" in text:
        gate_type = "provider_failure"
        source = "agent_initial_provider_wait"
    if not gate_type:
        return None
    return {
        "task_id": task["id"],
        "customer_id": task["customer_id"],
        "gate_type": gate_type,
        "gate_source": source,
        "evidence": {
            "processing_state": task.get("processing_state"),
            "task_type": task.get("task_type"),
            "auto_policy": task.get("auto_policy"),
            "reason_excerpt": text[:1000],
        },
        "recovery_hint": RECOVERY_HINTS[gate_type],
        "attempt_count": attempts,
        "max_attempts": max_attempts,
    }


def backfill_preview(limit: int = 1000) -> dict[str, Any]:
    conn = get_conn()
    try:
        rows = [
            dict(r) for r in conn.execute(
                """SELECT * FROM tasks
                   WHERE status='open'
                     AND (
                       processing_state='needs_human'
                       OR note LIKE '%:initial-provider-wait%'
                       OR task_type='human_review'
                       OR task_type='provider_retry'
                     )
                   ORDER BY updated_at,id LIMIT ?""",
                (max(1, min(int(limit or 1000), 5000)),),
            )
        ]
        items = []
        for task in rows:
            inferred = infer_task_gate(task)
            items.append({
                "task_id": task["id"],
                "processing_state": task.get("processing_state"),
                "task_type": task.get("task_type"),
                "inferred": inferred,
            })
        return {
            "scanned": len(items),
            "inferable": sum(1 for x in items if x["inferred"]),
            "unclassified": sum(1 for x in items if not x["inferred"]),
            "items": items,
        }
    finally:
        conn.close()


def list_gates(
    conn, *, status: str | None = None, gate_type: str | None = None,
    limit: int = 200,
) -> list[dict]:
    clauses = []
    args: list[Any] = []
    if status:
        if status not in GATE_STATUSES:
            raise GateError(f"unsupported status: {status}")
        clauses.append("g.status=?")
        args.append(status)
    if gate_type:
        if gate_type not in GATE_TYPES:
            raise GateError(f"unsupported gate_type: {gate_type}")
        clauses.append("g.gate_type=?")
        args.append(gate_type)
    where = "WHERE " + " AND ".join(clauses) if clauses else ""
    args.append(max(1, min(int(limit or 200), 1000)))
    return [
        _decode(r) for r in conn.execute(
            f"""SELECT g.*,c.name customer_name,t.action task_action,
                       t.processing_state,t.task_type
                FROM task_gates g
                JOIN tasks t ON t.id=g.task_id
                JOIN customers c ON c.id=g.customer_id
                {where}
                ORDER BY CASE g.status WHEN 'open' THEN 0 ELSE 1 END,
                         g.updated_at DESC,g.id DESC LIMIT ?""",
            tuple(args),
        )
    ]
