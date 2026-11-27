"""Structured evidence log for P1 high-risk operational tasks.

Recording evidence never approves, retries, schedules, cancels or sends anything.
"""
import json
from typing import Any

from db import IdGen, now_str
import services as SV

MARKER = "【系统高风险异常待处理】"
ALLOWED = {"pending", "confirmed_sent", "confirmed_not_sent", "cancel_confirmed", "conflict"}


class VerificationError(ValueError):
    pass


def _task_issue(task: dict) -> str:
    note = str(task.get("note") or "")
    if not note.startswith(MARKER):
        raise VerificationError("该待办不是 P1 高风险异常待办")
    for line in note.splitlines():
        if line.startswith("异常键："):
            key = line.split("：", 1)[1].strip()
            if key:
                return key
    raise VerificationError("P1 待办缺少异常键")


def _source(issue_key: str) -> tuple[str, str]:
    if ":" not in issue_key:
        raise VerificationError("异常键格式无效")
    kind, ref = issue_key.split(":", 1)
    if kind not in {"email", "whatsapp", "notice"} or not ref:
        raise VerificationError("异常键来源无效")
    return kind, ref


def record(conn, task_id: str, *, conclusion: str, email_mcp_state: str | None = None,
           smtp_status: str | None = None, message_id: str | None = None,
           bridge_state: str | None = None, extension_status: str | None = None,
           crm_event_id: str | None = None, evidence: dict[str, Any] | None = None,
           note: str | None = None, checked_by: str = "agent",
           checked_at: str | None = None) -> dict:
    if conclusion not in ALLOWED:
        raise VerificationError("无效核验结论")
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise VerificationError("task not found")
    task = dict(row)
    issue_key = _task_issue(task)
    source_kind, source_ref = _source(issue_key)
    sent_evidence = (
        str(smtp_status or "").lower() == "sent"
        or str(extension_status or "").lower() == "sent"
        or bool(crm_event_id)
        or str(email_mcp_state or "").lower() in {"sent", "sent_archive_failed"}
        or str(bridge_state or "").lower() == "sent"
    )
    if conclusion == "confirmed_not_sent" and sent_evidence:
        raise VerificationError("存在发送成功证据，不能记录为 confirmed_not_sent")
    if conclusion == "confirmed_not_sent" and not any((email_mcp_state, smtp_status, bridge_state, extension_status, message_id, crm_event_id, evidence)):
        raise VerificationError("confirmed_not_sent 必须提供至少一项可核查的传输证据")
    if conclusion == "confirmed_sent" and not sent_evidence:
        raise VerificationError("confirmed_sent 必须至少提供一项发送成功证据")
    if conclusion == "cancel_confirmed" and str(bridge_state or email_mcp_state or "").lower() not in {"cancelled", "canceled"}:
        raise VerificationError("cancel_confirmed 必须提供权威端 cancelled 状态")
    if conclusion == "conflict" and not (note or evidence):
        raise VerificationError("证据冲突必须说明冲突内容或提供 evidence")
    checked_at = checked_at or now_str()
    vid = IdGen(conn, "p1_verifications", "P1V").next()
    payload = json.dumps(evidence or {}, ensure_ascii=False, sort_keys=True)
    conn.execute("""INSERT INTO p1_verifications
        (id,task_id,customer_id,issue_key,source_kind,source_ref_id,conclusion,email_mcp_state,smtp_status,
         message_id,bridge_state,extension_status,crm_event_id,evidence_json,note,checked_by,checked_at,created_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (vid, task_id, task["customer_id"], issue_key, source_kind, source_ref, conclusion,
         email_mcp_state, smtp_status, message_id, bridge_state, extension_status, crm_event_id,
         payload, note, checked_by, checked_at, now_str()))
    SV.log_change(conn, "tasks", task_id, "p1_verification", None, vid,
                  reason=f"P1 核验结论 {conclusion}；异常键 {issue_key}", actor=checked_by)
    return get_one(conn, vid)


def get_one(conn, verification_id: str) -> dict:
    row = conn.execute("SELECT * FROM p1_verifications WHERE id=?", (verification_id,)).fetchone()
    if not row:
        raise VerificationError("verification not found")
    d = dict(row)
    try:
        d["evidence"] = json.loads(d.pop("evidence_json") or "{}")
    except Exception:
        d["evidence"] = {}
        d.pop("evidence_json", None)
    return d


def history(conn, task_id: str) -> list[dict]:
    rows = conn.execute("SELECT id FROM p1_verifications WHERE task_id=? ORDER BY checked_at DESC,id DESC", (task_id,)).fetchall()
    return [get_one(conn, r["id"]) for r in rows]


def disposition(conn, task_id: str) -> dict:
    """Return a read-only safe next-step suggestion from the latest human/agent verification."""
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise VerificationError("task not found")
    task = dict(row)
    issue_key = _task_issue(task)
    source_kind, source_ref = _source(issue_key)
    hist = history(conn, task_id)
    latest = hist[0] if hist else None
    base = {
        "task_id": task_id, "issue_key": issue_key, "source_kind": source_kind,
        "source_ref_id": source_ref, "latest_verification": latest,
        "read_only": True, "action": "verify", "level": "warning",
        "title": "继续核验", "detail": "尚无足够证据，保持 fail-closed；不要重发、改排程或手工关闭 P1 待办。",
        "can_enter_retry_review": False,
    }
    if not latest:
        return base
    conclusion = latest.get("conclusion")
    if conclusion == "confirmed_sent":
        base.update(action="sync_sent", level="danger", title="已确认发送：禁止重发",
                    detail="先确保发送结果已同步到 CRM outbound event；若 CRM 已有发送事件，则等待异常同步器自动收口。任何重发都应被阻止。")
        return base
    if conclusion == "cancel_confirmed":
        base.update(action="sync_cancelled", level="safe", title="取消已确认：只做状态收口",
                    detail="核对 outbox/通知是否已同步为 cancelled/resolved；未同步时先刷新传输结果。不要创建替代发送。")
        return base
    if conclusion == "conflict":
        base.update(action="investigate_conflict", level="danger", title="证据冲突：停止所有外发动作",
                    detail="重新读取 CRM 与权威传输端；在冲突解决前禁止重发、取消重试或创建新的并行发送计划。")
        return base
    if conclusion == "pending":
        return base
    if conclusion == "confirmed_not_sent":
        if source_kind == "email":
            r = conn.execute("SELECT * FROM email_outbox WHERE id=?", (source_ref,)).fetchone()
            if not r:
                raise VerificationError("email_outbox not found")
            d = dict(r)
            approval_valid = bool(d.get("approval_status") == "approved" and d.get("approved_content_hash") and d.get("approved_content_hash") == d.get("content_hash"))
            sent_evidence = bool(d.get("crm_event_id") or d.get("sent_at") or d.get("smtp_status") == "sent" or d.get("status") in {"sent", "sent_archive_failed"})
            retry_candidate = bool(d.get("status") == "failed" and approval_valid and not sent_evidence and not d.get("smtp_message_id") and not d.get("email_mcp_msgid"))
        elif source_kind == "whatsapp":
            r = conn.execute("SELECT * FROM whatsapp_outbox WHERE id=?", (source_ref,)).fetchone()
            if not r:
                raise VerificationError("whatsapp_outbox not found")
            d = dict(r)
            approval_valid = bool(d.get("approval_status") == "approved" and d.get("approved_content_hash") and d.get("approved_content_hash") == d.get("content_hash"))
            sent_evidence = bool(d.get("sent_event_id") or d.get("status") == "sent" or d.get("extension_status") == "sent")
            retry_candidate = bool(d.get("status") in {"failed", "missed"} and approval_valid and not sent_evidence and d.get("bridge_task_id"))
        else:
            retry_candidate = False
            approval_valid = False
        if retry_candidate:
            base.update(action="retry_review", level="safe", title="确认未发送：可进入安全重排检查",
                        detail="仅进入现有安全重试/重排检查，不会自动执行。系统仍需再次核对旧 durable job/Bridge 状态、当前批准 hash 和动态风控。",
                        can_enter_retry_review=True)
        elif approval_valid:
            base.update(action="blocked_retry", level="warning", title="确认未发送，但暂不能安全重排",
                        detail="批准版本仍有效，但当前 outbox/传输标识不满足安全重排前置条件；先同步旧任务状态。")
        else:
            base.update(action="reapprove_required", level="warning", title="确认未发送，但批准版本已失效",
                        detail="如仍需发送，必须重新生成/核对当前版本并走人工审批；P1 核验本身不构成发送授权。")
        return base


def validate_retry_provenance(conn, *, task_id: str, verification_id: str,
                              source_kind: str, source_ref_id: str) -> dict:
    """Validate that a retry/reschedule is traceably based on the latest confirmed-not-sent P1 evidence."""
    if source_kind not in {"email", "whatsapp"}:
        raise VerificationError("P1 重排来源渠道无效")
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise VerificationError("P1 来源待办不存在")
    issue_key = _task_issue(dict(row))
    kind, ref = _source(issue_key)
    if kind != source_kind or ref != source_ref_id:
        raise VerificationError("P1 来源待办与当前发送记录不匹配")
    vr = conn.execute("SELECT * FROM p1_verifications WHERE id=? AND task_id=?", (verification_id, task_id)).fetchone()
    if not vr:
        raise VerificationError("P1 核验记录不存在或不属于该待办")
    latest = conn.execute("SELECT id,conclusion FROM p1_verifications WHERE task_id=? ORDER BY checked_at DESC,id DESC LIMIT 1", (task_id,)).fetchone()
    if not latest or latest["id"] != verification_id:
        raise VerificationError("P1 核验记录已不是最新结论，请重新核验")
    if vr["conclusion"] != "confirmed_not_sent":
        raise VerificationError("只有 confirmed_not_sent 的最新 P1 核验才能作为安全重排来源")
    entity = "email_outbox" if source_kind == "email" else "whatsapp_outbox"
    used = conn.execute("""SELECT 1 FROM change_log
                           WHERE entity=? AND entity_id=? AND field='p1_retry_provenance'
                             AND new_value=? LIMIT 1""",
                        (entity, source_ref_id, f"{task_id}|{verification_id}")).fetchone()
    if used:
        raise VerificationError("该 P1 核验已经用于一次安全重排；如再次失败，必须重新核验后才能再次重排")
    disp = disposition(conn, task_id)
    if disp.get("action") != "retry_review" or not disp.get("can_enter_retry_review"):
        raise VerificationError("当前状态已不满足 P1 安全重排条件，请重新核验")
    return {
        "task_id": task_id,
        "verification_id": verification_id,
        "issue_key": issue_key,
        "conclusion": vr["conclusion"],
        "checked_at": vr["checked_at"],
        "checked_by": vr["checked_by"],
    }
