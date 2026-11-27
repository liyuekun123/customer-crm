"""Close or retain a P1 task after a provenance-linked retry reaches a real result.

This module never dispatches. It only writes audit/change state after transport evidence
has already been applied by the normal Email/WhatsApp result-sync path.
"""
from __future__ import annotations

from db import now_str
import services as SV


def _latest_provenance(conn, entity: str, outbox_id: str) -> dict | None:
    row = conn.execute("""SELECT new_value,reason,changed_at FROM change_log
                          WHERE entity=? AND entity_id=? AND field='p1_retry_provenance'
                          ORDER BY id DESC LIMIT 1""", (entity, outbox_id)).fetchone()
    if not row:
        return None
    raw = str(row["new_value"] or "")
    if "|" not in raw:
        return None
    task_id, verification_id = raw.split("|", 1)
    if not task_id or not verification_id:
        return None
    return {"task_id": task_id, "verification_id": verification_id,
            "reason": row["reason"], "linked_at": row["changed_at"]}


def linked_retry_state(conn, source_kind: str, source_ref_id: str) -> dict | None:
    entity = "email_outbox" if source_kind == "email" else "whatsapp_outbox"
    return _latest_provenance(conn, entity, source_ref_id)


def chain(conn, task_id: str) -> dict:
    """Read-only P1 lifecycle view: verification -> retry provenance -> final result."""
    task_row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not task_row:
        raise KeyError(task_id)
    task = dict(task_row)
    note = str(task.get("note") or "")
    issue_key = None
    risk_code = None
    risk_reason = None
    for line in note.splitlines():
        if line.startswith("异常键："):
            issue_key = line.split("：", 1)[1].strip()
        elif line.startswith("风险类型："):
            risk_code = line.split("：", 1)[1].strip() or None
        elif line.startswith("原因："):
            risk_reason = line.split("：", 1)[1].strip() or None
    if not issue_key or ":" not in issue_key:
        return {"task_id": task_id, "task_status": task.get("status"), "phase": "unknown", "issue_key": issue_key,
                "risk_code": risk_code, "risk_reason": risk_reason, "items": []}
    source_kind, source_ref_id = issue_key.split(":", 1)
    entity = "email_outbox" if source_kind == "email" else "whatsapp_outbox" if source_kind == "whatsapp" else None
    verifications = [dict(r) for r in conn.execute("""SELECT id,conclusion,checked_by,checked_at,note
                                                       FROM p1_verifications WHERE task_id=?
                                                       ORDER BY checked_at,id""", (task_id,))]
    provenance = _latest_provenance(conn, entity, source_ref_id) if entity else None
    final = None
    outbox_status = None
    if entity:
        table = entity
        status_row = conn.execute(f"SELECT status FROM {table} WHERE id=?", (source_ref_id,)).fetchone()
        outbox_status = status_row["status"] if status_row else None
        frow = conn.execute("""SELECT new_value,reason,changed_at FROM change_log
                               WHERE entity=? AND entity_id=? AND field='p1_retry_final_result'
                               ORDER BY id DESC LIMIT 1""", (entity, source_ref_id)).fetchone()
        if frow:
            raw = str(frow["new_value"] or "")
            status, _, event_id = raw.partition("|")
            final = {"status": status, "event_id": event_id or None, "reason": frow["reason"], "changed_at": frow["changed_at"]}
    if final:
        if final["status"] in {"sent", "sent_archive_failed"}:
            phase, label = "completed_sent", "最终已发送并闭环"
        elif final["status"] == "cancelled":
            phase, label = "completed_cancelled", "最终已取消并闭环"
        elif final["status"] == "failed":
            phase, label = "retry_failed", "安全重排再次失败"
        else:
            phase, label = "final_unknown", f"最终状态：{final['status']}"
    elif provenance:
        if outbox_status in {"scheduled", "sending", "awaiting_confirmation"}:
            phase, label = "waiting_result", "已安全重排，等待最终结果"
        elif outbox_status in {"failed", "missed"}:
            phase, label = "retry_failed", "重排后仍失败，等待核验"
        else:
            phase, label = "retry_linked", "已进入安全重排链路"
    elif verifications:
        phase, label = "verified", "已核验，尚未进入重排"
    else:
        phase, label = "unverified", "尚未核验"
    return {
        "task_id": task_id, "task_status": task.get("status"), "issue_key": issue_key,
        "risk_code": risk_code, "risk_reason": risk_reason,
        "source_kind": source_kind, "source_ref_id": source_ref_id, "outbox_status": outbox_status,
        "phase": phase, "phase_label": label, "verifications": verifications,
        "provenance": provenance, "final_result": final, "read_only": True,
    }


def summary(conn) -> dict:
    """Read-only aggregate used by top stats and the board."""
    rows = conn.execute("""SELECT id,status FROM tasks
                           WHERE note LIKE '【系统高风险异常待处理】%'""").fetchall()
    out = {
        "total": len(rows), "open": 0, "closed": 0, "waiting_result": 0,
        "retry_failed": 0, "completed_sent": 0, "completed_cancelled": 0,
        "risk_counts": {}, "open_risk_counts": {},
    }
    for r in rows:
        if r["status"] == "open":
            out["open"] += 1
        else:
            out["closed"] += 1
        try:
            c = chain(conn, r["id"])
            phase = c.get("phase")
            risk = c.get("risk_code") or "unclassified"
        except KeyError:
            phase = None
            risk = "unclassified"
        if phase in out:
            out[phase] += 1
        out["risk_counts"][risk] = out["risk_counts"].get(risk, 0) + 1
        if r["status"] == "open":
            out["open_risk_counts"][risk] = out["open_risk_counts"].get(risk, 0) + 1
    return out


def apply_final_result(conn, *, source_kind: str, source_ref_id: str, status: str,
                       event_id: str | None = None, evidence: str | None = None) -> dict:
    """Attach final transport result to the P1 chain; close only on sent/cancelled.

    failed remains open so the original safety task continues to demand attention.
    The operation is idempotent through change_log field/value checks.
    """
    entity = "email_outbox" if source_kind == "email" else "whatsapp_outbox"
    prov = _latest_provenance(conn, entity, source_ref_id)
    if not prov:
        return {"linked": False, "closed": False, "status": status}
    task = conn.execute("SELECT * FROM tasks WHERE id=?", (prov["task_id"],)).fetchone()
    if not task:
        return {"linked": True, "closed": False, "status": status, "missing_task": True}
    final_value = f"{status}|{event_id or ''}"
    prior = conn.execute("""SELECT new_value FROM change_log WHERE entity=? AND entity_id=?
                            AND field='p1_retry_final_result' ORDER BY id DESC LIMIT 1""",
                         (entity, source_ref_id)).fetchone()
    if not prior or prior["new_value"] != final_value:
        SV.log_change(
            conn, entity, source_ref_id, "p1_retry_final_result",
            prior["new_value"] if prior else None, final_value,
            reason=(f"P1 重排最终结果：task={prov['task_id']}；verification={prov['verification_id']}；"
                    f"status={status}；event={event_id or '-'}；evidence={evidence or '-'}"),
            actor="system",
        )
    now = now_str()
    closed = False
    if status in {"sent", "sent_archive_failed", "cancelled"} and task["status"] == "open":
        conn.execute("UPDATE tasks SET status='done',done_at=?,updated_at=? WHERE id=? AND status='open'",
                     (now, now, prov["task_id"]))
        reason = ("P1 重排已取得发送成功证据，关闭高风险核验待办"
                  if status in {"sent", "sent_archive_failed"}
                  else "P1 重排任务已确认取消，关闭高风险核验待办")
        SV.log_change(conn, "tasks", prov["task_id"], "status", "open", "done",
                      reason=f"{reason}；source={source_kind}:{source_ref_id}；verification={prov['verification_id']}",
                      actor="system")
        closed = True
    elif status == "failed" and task["status"] == "open":
        SV.log_change(conn, "tasks", prov["task_id"], "p1_retry_result", None, "failed",
                      reason=(f"P1 安全重排再次失败；保持待办 open；source={source_kind}:{source_ref_id}；"
                              f"verification={prov['verification_id']}；evidence={evidence or '-'}"),
                      actor="system")
    return {"linked": True, "closed": closed, "status": status,
            "task_id": prov["task_id"], "verification_id": prov["verification_id"]}
