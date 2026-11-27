"""Keep P1 operational exceptions tracked without polluting the main business todo queue.

P1 items belong to the attention center / non-actionable waiting view. This service never
sends, retries, cancels, approves, or edits outbound content; it only creates/closes
idempotent non-send monitoring tasks backed by current high-risk evidence.
"""
import os
import threading

from db import IdGen, get_conn, now_str
import crm_runtime_control as RUNTIME_CONTROL
from importers import common as C
import services as SV
import p1_retry_lifecycle as P1RL

_MARKER = "【系统高风险异常待处理】"
_INTERVAL = max(15, int(os.environ.get("ATTENTION_TASK_SYNC_INTERVAL", "30")))
_stop = threading.Event()
_thread = None


def _contains_uncertain_transport(detail: str) -> bool:
    text = str(detail or "").lower()
    return any(k in text for k in (
        "未确认", "cannot safely", "idempotency", "external_id",
        "取消失败", "等待扩展确认", "cancel_requested", "cancel failed", "cancel_failed",
    ))


def _email_p1_reason(d: dict) -> tuple[str, str] | None:
    """Return (risk_code, detail) only for duplicate-send / state-conflict risk."""
    status = str(d.get("status") or "").lower()
    sent_evidence = bool(d.get("crm_event_id") or d.get("sent_at") or str(d.get("smtp_status") or "").lower() == "sent")
    if status == "failed" and sent_evidence:
        return "state_conflict_sent_vs_failed", "CRM/SMTP 已有 sent 证据，但 Email outbox 仍为 failed；存在重复发送风险"
    detail = str(d.get("error") or "")
    if d.get("needs_attention") and _contains_uncertain_transport(detail):
        return "transport_result_uncertain", detail or "Email 发送/取消结果未确认"
    return None


def _whatsapp_p1_reason(d: dict) -> tuple[str, str] | None:
    """Ordinary failed/missed is NOT P1. Escalate only uncertainty/conflict/cancel risk."""
    status = str(d.get("status") or "").lower()
    ext = str(d.get("extension_status") or "").lower()
    detail = str(d.get("error") or "")
    sent_evidence = bool(d.get("sent_event_id") or ext == "sent")
    if status == "awaiting_confirmation":
        return "send_result_unconfirmed", detail or "WhatsApp 发送结果未确认"
    if status in {"failed", "missed", "scheduled", "sending"} and sent_evidence:
        return "state_conflict_sent_vs_unsent", "存在 sent 证据，但 CRM 状态仍不是 sent；存在重复发送风险"
    if d.get("needs_attention") and _contains_uncertain_transport(detail):
        if "取消" in detail or "cancel" in detail.lower() or "等待扩展确认" in detail:
            return "cancel_unconfirmed", detail or "WhatsApp 取消结果未确认"
        return "transport_result_uncertain", detail or "WhatsApp 发送结果未确认"
    return None


def _active_high_risk(conn) -> dict[str, dict]:
    items: dict[str, dict] = {}
    for r in conn.execute("""SELECT e.id,e.customer_id,e.status,e.error,e.needs_attention,e.smtp_status,e.crm_event_id,e.sent_at,c.name customer_name
                             FROM email_outbox e JOIN customers c ON c.id=e.customer_id
                             WHERE e.needs_attention=1 OR e.status='failed'"""):
        d=dict(r); reason=_email_p1_reason(d)
        if reason:
            code, detail = reason; key=f"email:{d['id']}"
            items[key]={"key":key,"customer_id":d["customer_id"],"ref_id":d["id"],"channel":"Email","risk_code":code,"detail":detail}
    for r in conn.execute("""SELECT w.id,w.customer_id,w.status,w.error,w.needs_attention,w.extension_status,w.sent_event_id,c.name customer_name
                             FROM whatsapp_outbox w JOIN customers c ON c.id=w.customer_id
                             WHERE w.needs_attention=1 OR w.status IN ('awaiting_confirmation','failed','missed','scheduled','sending')"""):
        d=dict(r); reason=_whatsapp_p1_reason(d)
        if reason:
            code, detail = reason; key=f"whatsapp:{d['id']}"
            items[key]={"key":key,"customer_id":d["customer_id"],"ref_id":d["id"],"channel":"WhatsApp","risk_code":code,"detail":detail}
    for r in conn.execute("""SELECT n.id,n.customer_id,n.title,n.body FROM crm_notifications n
                             WHERE n.is_resolved=0 AND n.kind='whatsapp_cancel_failed' AND n.customer_id IS NOT NULL"""):
        d=dict(r); key=f"notice:{d['id']}"; items[key]={"key":key,"customer_id":d["customer_id"],"ref_id":d["id"],"channel":"WhatsApp","risk_code":"cancel_failed_notification","detail":d.get("body") or d.get("title") or "取消失败"}
    return items


def reconcile(conn) -> dict:
    """Idempotently create one workbench task per active P1 issue and close recovered ones."""
    active=_active_high_risk(conn); now=now_str(); created=[]; closed=[]
    existing={}
    for r in conn.execute("SELECT * FROM tasks WHERE status='open' AND note LIKE ?", (_MARKER+"%",)):
        d=dict(r); note=str(d.get("note") or ""); key=None
        for line in note.splitlines():
            if line.startswith("异常键："):
                key=line.split("：",1)[1].strip(); break
        if key:
            existing[key]=d
            if d.get("kind") != "waiting":
                conn.execute("UPDATE tasks SET kind='waiting',updated_at=? WHERE id=?", (now, d["id"]))
                d["kind"] = "waiting"
    for key,item in active.items():
        if key in existing: continue
        action=f"立即核对高风险异常：{item['channel']} {item['ref_id']}"
        note=f"{_MARKER}\n异常键：{key}\n风险类型：{item.get('risk_code') or 'high_risk_transport'}\n原因：{item['detail']}\n只允许人工核对真实发送/取消状态；禁止自动重发。"
        tid = C.add_structured_task(
            conn, IdGen(conn, "tasks", "TSK"), item["customer_id"],
            action=action, due_date=now, kind="waiting", priority="A",
            note=note, is_send=0, task_type="transport_attention",
            trigger_type="high_risk_transport", trigger_at=now,
            max_attempts=1, requires_approval=True, auto_policy="human_review",
            policy={
                "channel": (
                    "whatsapp" if item["channel"] == "WhatsApp"
                    else "email" if item["channel"] == "Email"
                    else "any"
                ),
                "allow_channel_switch": False,
                "requires_approval": True,
            },
            next_worker_at=now,
        )
        SV.log_change(conn,"tasks",tid,"status",None,"open",reason=f"P1 异常进入异常处理/等待区：{key}",actor="system")
        created.append(tid)
    # A P1 that already entered a provenance-linked retry stays open while that retry is
    # scheduled/sending/failed. Rescheduling alone is not a successful resolution.
    for key, task in existing.items():
        if key in active:
            continue
        if ":" in key:
            kind, ref = key.split(":", 1)
            if kind in {"email", "whatsapp"}:
                prov = P1RL.linked_retry_state(conn, kind, ref)
                if prov and prov.get("task_id") == task.get("id"):
                    table = "email_outbox" if kind == "email" else "whatsapp_outbox"
                    row = conn.execute(f"SELECT status FROM {table} WHERE id=?", (ref,)).fetchone()
                    if row and row["status"] in {"scheduled", "sending", "awaiting_confirmation", "failed", "missed"}:
                        active[key] = {"key": key, "customer_id": task.get("customer_id"), "ref_id": ref,
                                       "channel": "Email" if kind == "email" else "WhatsApp",
                                       "detail": f"P1 安全重排仍在等待最终结果：{row['status']}"}

    # If an already-open P1 uncertainty has now landed on a definite
    # failed/missed transport state, do not close it before the P3.4 verifier
    # can record confirmed_not_sent. Ordinary failed/missed rows still do not
    # create new P1 tasks; this rule only preserves an existing safety task.
    for key, task in existing.items():
        if key in active or ":" not in key:
            continue
        kind, ref = key.split(":", 1)
        if kind == "email":
            row = conn.execute(
                """SELECT status,smtp_status,crm_event_id,sent_at,needs_attention
                   FROM email_outbox WHERE id=?""",
                (ref,),
            ).fetchone()
            if (
                row
                and str(row["status"] or "").lower() == "failed"
                and int(row["needs_attention"] or 0) == 1
                and not row["crm_event_id"]
                and not row["sent_at"]
                and str(row["smtp_status"] or "").lower() not in {"sent","partial"}
            ):
                active[key] = {
                    "key": key, "customer_id": task.get("customer_id"),
                    "ref_id": ref, "channel": "Email",
                    "detail": "原高风险发送异常已落到 failed；等待 P3.4 权威证据确认是否真正未发送。",
                    "risk_code": "awaiting_not_sent_verification",
                }
        elif kind == "whatsapp":
            row = conn.execute(
                """SELECT status,extension_status,sent_event_id,needs_attention
                   FROM whatsapp_outbox WHERE id=?""",
                (ref,),
            ).fetchone()
            if (
                row
                and str(row["status"] or "").lower() in {"failed","missed"}
                and int(row["needs_attention"] or 0) == 1
                and not row["sent_event_id"]
                and str(row["extension_status"] or "").lower() != "sent"
            ):
                active[key] = {
                    "key": key, "customer_id": task.get("customer_id"),
                    "ref_id": ref, "channel": "WhatsApp",
                    "detail": "原高风险发送异常已落到 failed/missed；等待 P3.4 权威证据确认是否真正未发送。",
                    "risk_code": "awaiting_not_sent_verification",
                }

    # A definitive confirmed_not_sent verification is not a recovered
    # anomaly yet: it is the human/safety gate that permits one controlled
    # retry review. Keep that P1 task open until it is either consumed by a
    # provenance-linked retry or explicitly superseded by sent/cancelled.
    for key, task in existing.items():
        if key in active:
            continue
        latest = conn.execute(
            """SELECT conclusion FROM p1_verifications
               WHERE task_id=? ORDER BY checked_at DESC,id DESC LIMIT 1""",
            (task["id"],),
        ).fetchone()
        if latest and latest["conclusion"] == "confirmed_not_sent":
            if ":" in key:
                kind, ref = key.split(":", 1)
                active[key] = {
                    "key": key,
                    "customer_id": task.get("customer_id"),
                    "ref_id": ref,
                    "channel": "Email" if kind == "email" else "WhatsApp",
                    "detail": "已确认未发送；等待一次受控安全重排审查，当前禁止自动重发。",
                    "risk_code": "confirmed_not_sent_retry_review",
                }

    for key,task in existing.items():
        if key in active: continue
        conn.execute("UPDATE tasks SET status='done',done_at=?,updated_at=? WHERE id=? AND status='open'",(now,now,task["id"]))
        SV.log_change(conn,"tasks",task["id"],"status","open","done",reason=f"P1 异常已恢复/收口：{key}",actor="system")
        closed.append(task["id"])
    return {"active":len(active),"created":created,"closed":closed}


def sync_once() -> dict:
    conn=get_conn()
    try:
        result=reconcile(conn); conn.commit(); return result
    finally:
        conn.close()


def _loop():
    import release_drain as DRAIN
    while not _stop.wait(_INTERVAL):
        if not RUNTIME_CONTROL.automation_enabled():
            continue
        try: DRAIN.run("crm",sync_once)
        except Exception as exc: print("[attention-task-sync]", exc)


def start():
    global _thread
    if _thread and _thread.is_alive(): return
    _stop.clear(); _thread=threading.Thread(target=_loop,name="attention-task-sync",daemon=True); _thread.start()


def stop():
    _stop.set()
