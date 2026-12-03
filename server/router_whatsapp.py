"""CRM WhatsApp outbox approval + local scheduler dispatch."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from db import IdGen, get_conn, now_str
import inbound_reply_task_service as IRT
import notification_service as NS
import services as SV
import whatsapp_outbox_service as WOS
import whatsapp_scheduler_client as WSC
import whatsapp_result_sync as WRS
import whatsapp_history_sync as WHS
import p1_verification_service as P1VS

router = APIRouter(prefix="/api", tags=["whatsapp-outbox"])
ACTOR = "web"
_PRE_SCHEDULE = {"draft", "awaiting_approval", "approved"}


class WhatsAppInboundConfirmIn(BaseModel):
    contact_id: str


class WhatsAppDraftIn(BaseModel):
    contact_id: Optional[str] = None
    task_id: Optional[str] = None
    recipient_name: str
    phone_e164: str
    message: str
    send_at_beijing: str
    mode: Optional[str] = "auto_send"


class WhatsAppDraftPatch(BaseModel):
    recipient_name: Optional[str] = None
    phone_e164: Optional[str] = None
    message: Optional[str] = None
    send_at_beijing: Optional[str] = None
    mode: Optional[str] = None


class WhatsAppApprovalIn(BaseModel):
    expected_content_hash: str
    approved_by: Optional[str] = "user"


class WhatsAppDispatchIn(BaseModel):
    expected_content_hash: str


class WhatsAppRescheduleIn(BaseModel):
    expected_content_hash: str
    send_at_beijing: str
    p1_task_id: Optional[str] = None
    p1_verification_id: Optional[str] = None


class WhatsAppPrepareRetryIn(BaseModel):
    send_at_beijing: str


class WhatsAppCancelIn(BaseModel):
    reason: Optional[str] = None


class WhatsAppManualResolutionIn(BaseModel):
    outcome: str
    sent_at_beijing: Optional[str] = None
    note: Optional[str] = None


class WhatsAppHistorySyncIn(BaseModel):
    phone_e164: str
    chat_title: Optional[str] = None
    limit: int = 50
    max_scrolls: int = 4


def _decode(row) -> dict:
    d = dict(row)
    try:
        import json
        d["ai_metadata"] = json.loads(d.get("ai_metadata_json") or "{}")
    except Exception:
        d["ai_metadata"] = {}
    d["approval_valid"] = WOS.approval_valid(d)
    d["external_id"] = d.get("id")
    if d.get("status") in {"failed", "missed"}:
        if d.get("sent_event_id"):
            d["retry_state"], d["retry_reason"] = "blocked_sent", "已有 CRM 发送事件，禁止重试"
        elif not d.get("approval_valid"):
            d["retry_state"], d["retry_reason"] = "reapprove", "当前批准版本已失效，需要重新审批"
        elif not d.get("bridge_task_id"):
            d["retry_state"], d["retry_reason"] = "blocked_missing_task", "缺少原 Bridge 任务，不能安全重试"
        else:
            d["retry_state"], d["retry_reason"] = "retryable", "原批准版本和 Bridge 任务有效，可以重新排程"
    return d


def _select_one(conn, outbox_id: str):
    return conn.execute(
        """SELECT w.*,c.name customer_name,c.country customer_country,
                  c.excluded customer_excluded,c.merged_into customer_merged_into,
                  ct.name contact_name,ct.whatsapp contact_whatsapp,
                  ct.is_do_not_send contact_do_not_send,
                  t.action task_action,t.status task_status,t.due_date task_due_date,
                  a.id reply_assist_id,a.event_id reply_context_event_id,a.status reply_assist_status
           FROM whatsapp_outbox w
           JOIN customers c ON c.id=w.customer_id
           LEFT JOIN contacts ct ON ct.id=w.contact_id
           LEFT JOIN tasks t ON t.id=w.task_id
           LEFT JOIN whatsapp_reply_assist a ON a.reply_outbox_id=w.id
           WHERE w.id=?""",
        (outbox_id,),
    ).fetchone()


def _ensure_reply_context_current(conn, outbox_id: str) -> None:
    stale = conn.execute(
        "SELECT id,event_id FROM whatsapp_reply_assist WHERE reply_outbox_id=? AND status='stale' LIMIT 1",
        (outbox_id,),
    ).fetchone()
    if stale:
        raise HTTPException(409, f"该 WhatsApp 草稿基于旧客户回复 {stale['event_id']}，客户已有更新消息；请重新处理最新回复")


def _mark_retry_waiting_result(conn, row: dict, *, send_at: str, bridge_id: str | None) -> None:
    """A successful user-authorized retry is no longer a human-action failure task.

    Keep the source Task open until transport result sync can close it, but remove
    the stale needs_human state and describe the actual waiting condition.
    """
    task_id = str(row.get("task_id") or "").strip()
    if not task_id or str(row.get("task_status") or "") != "open":
        return
    task = conn.execute("SELECT action,note,processing_state FROM tasks WHERE id=? AND status='open'", (task_id,)).fetchone()
    if not task:
        return
    now = now_str()
    recipient = str(row.get("recipient_name") or row.get("customer_name") or row.get("customer_id") or "客户").strip()
    action = f"{recipient} WhatsApp 已安全重排至 {send_at}，等待 Scheduler 实际发送结果"
    marker = f"【{now} WhatsApp 安全重排】已由用户重新审批并排程至 {send_at}；Bridge={bridge_id or '-'}。当前只等待真实 sent/failed 回执，不需要再次人工发送或重复排程。"
    note = str(task["note"] or "").rstrip()
    if marker not in note:
        note = (note + "\n" + marker).strip()
    conn.execute(
        """UPDATE tasks SET action=?,note=?,processing_state='idle',
                  claimed_by=NULL,claimed_at=NULL,lease_until=NULL,
                  due_date=NULL,next_worker_at=NULL,updated_at=? WHERE id=?""",
        (action, note, now, task_id),
    )
    if str(task["action"] or "") != action:
        SV.log_change(conn, "tasks", task_id, "action", task["action"], action,
                      reason=f"关联 WhatsApp {row.get('id')} 已安全重排，转为等待真实发送结果", actor=ACTOR)
    if str(task["processing_state"] or "") != "idle":
        SV.log_change(conn, "tasks", task_id, "processing_state", task["processing_state"], "idle",
                      reason="安全重排已完成，不再需要人工处理；等待传输回执", actor=ACTOR)


def _validate_links(conn, customer_id: str, contact_id: str | None, task_id: str | None):
    customer = conn.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone()
    if not customer:
        raise HTTPException(404, "customer not found")
    contact = None
    if contact_id:
        contact = conn.execute(
            "SELECT * FROM contacts WHERE id=? AND customer_id=?", (contact_id, customer_id)
        ).fetchone()
        if not contact:
            raise HTTPException(400, "contact_id 不属于当前客户")
    if task_id:
        task = conn.execute(
            "SELECT * FROM tasks WHERE id=? AND customer_id=?", (task_id, customer_id)
        ).fetchone()
        if not task:
            raise HTTPException(400, "task_id 不属于当前客户")
        if task["status"] != "open":
            raise HTTPException(409, f"关联待办已不是 open（当前 {task['status']}），禁止创建 WhatsApp 待发消息")
    return dict(customer), dict(contact) if contact else None


@router.get("/whatsapp-approvals")
def list_whatsapp_approvals(request: Request = None):
    # Keep the list scope identical to the navbar count. Existing unattributed
    # legacy WhatsApp drafts stay visible to Alex only.
    from router_email import _email_review_scope_sql
    owner_where, owner_args = _email_review_scope_sql(request, "w")
    conn = get_conn()
    try:
        rows = [
            _decode(r) for r in conn.execute(
                f"""SELECT w.*,c.name customer_name,c.country customer_country,
                          c.excluded customer_excluded,c.merged_into customer_merged_into,
                          ct.name contact_name,ct.whatsapp contact_whatsapp,
                          ct.is_do_not_send contact_do_not_send,
                          t.action task_action,t.status task_status,t.due_date task_due_date,t.note task_note,
                          t.kind task_kind,t.is_send task_is_send,
                          (SELECT pt.id FROM tasks pt
                             WHERE pt.status='open'
                               AND pt.note LIKE '【系统高风险异常待处理】%'
                               AND pt.note LIKE ('%异常键：whatsapp:' || w.id || '%')
                             ORDER BY pt.created_at DESC,pt.id DESC LIMIT 1) p1_attention_task_id,
                          a.id reply_assist_id,a.event_id reply_context_event_id,a.status reply_assist_status,
                          a.summary reply_assist_summary,a.suggested_next_step reply_assist_next_step,
                          re.channel reply_context_channel,re.occurred_at_bj reply_context_occurred_at_bj,
                          re.subject reply_context_subject,re.body reply_context_body,re.summary reply_context_summary
                   FROM whatsapp_outbox w
                   JOIN customers c ON c.id=w.customer_id
                   LEFT JOIN contacts ct ON ct.id=w.contact_id
                   LEFT JOIN tasks t ON t.id=w.task_id
                   LEFT JOIN whatsapp_reply_assist a ON a.reply_outbox_id=w.id
                   LEFT JOIN events re ON re.id=a.event_id
                   WHERE {owner_where} AND w.status IN
                     ('draft','awaiting_approval','approved','scheduled','sending',
                      'awaiting_confirmation','failed')
                   ORDER BY CASE w.status
                     WHEN 'awaiting_approval' THEN 0 WHEN 'draft' THEN 1
                     WHEN 'approved' THEN 2 WHEN 'scheduled' THEN 3
                     WHEN 'sending' THEN 4 WHEN 'awaiting_confirmation' THEN 5
                     WHEN 'failed' THEN 6 ELSE 7 END,
                     w.needs_attention DESC,w.updated_at DESC,w.id DESC""",
                owner_args,
            )
        ]
        sent = conn.execute(
            f"""SELECT COUNT(*) FROM whatsapp_outbox w
                WHERE {owner_where} AND w.status='sent'""",
            owner_args,
        ).fetchone()[0]
        return {
            "items": rows,
            "counts": {
                "awaiting_approval": sum(1 for x in rows if x["status"] == "awaiting_approval"),
                "draft": sum(1 for x in rows if x["status"] == "draft"),
                "approved": sum(1 for x in rows if x["status"] == "approved" and x["approval_valid"]),
                "scheduled": sum(1 for x in rows if x["status"] in {"scheduled", "sending"}),
                "attention": sum(1 for x in rows if x["status"] in {"failed", "awaiting_confirmation"} or x["needs_attention"]),
                "sent": sent,
            },
        }
    finally:
        conn.close()


@router.post("/customers/{customer_id}/whatsapp-outbox")
def create_whatsapp_outbox(customer_id: str, payload: WhatsAppDraftIn):
    conn = get_conn()
    try:
        customer, contact = _validate_links(conn, customer_id, payload.contact_id, payload.task_id)
        if customer.get("excluded") or customer.get("merged_into"):
            raise HTTPException(409, "客户已排除或合并，禁止创建 WhatsApp 待发消息")
        if customer.get("owner") == "Iris Sun":
            raise HTTPException(409, "该客户负责人为 Iris Sun，Alex WhatsApp 流程禁止创建待发消息")
        if contact and contact.get("is_do_not_send"):
            raise HTTPException(409, "联系人已标记禁止发送")
        try:
            clean = WOS.validate_payload(payload.model_dump())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if payload.task_id:
            existing = conn.execute(
                """SELECT * FROM whatsapp_outbox
                   WHERE task_id=? AND status NOT IN ('sent','cancelled')
                   ORDER BY updated_at DESC LIMIT 1""",
                (payload.task_id,),
            ).fetchone()
            if existing:
                if existing["content_hash"] == clean["content_hash"]:
                    return {"ok": True, "created": False, "item": _decode(_select_one(conn, existing["id"]))}
                raise HTTPException(409, f"该待办已有 WhatsApp 待发记录 {existing['id']}，请编辑原记录")
        wid = IdGen(conn, "whatsapp_outbox", "WAO").next()
        now = now_str()
        conn.execute(
            """INSERT INTO whatsapp_outbox
               (id,customer_id,contact_id,task_id,recipient_name,phone_e164,message,
                send_at_beijing,mode,status,approval_status,content_hash,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,'awaiting_approval','awaiting_approval',?,?,?)""",
            (
                wid, customer_id, payload.contact_id, payload.task_id,
                clean["recipient_name"], clean["phone_e164"], clean["message"],
                clean["send_at_beijing"], clean["mode"], clean["content_hash"], now, now,
            ),
        )
        SV.log_change(
            conn, "whatsapp_outbox", wid, "status", None, "awaiting_approval",
            reason="创建 WhatsApp 待审核消息", actor="agent",
        )
        conn.commit()
        return {"ok": True, "created": True, "item": _decode(_select_one(conn, wid))}
    finally:
        conn.close()


@router.patch("/whatsapp-outbox/{outbox_id}")
def patch_whatsapp_outbox(outbox_id: str, payload: WhatsAppDraftPatch):
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM whatsapp_outbox WHERE id=?", (outbox_id,)).fetchone()
        if not row:
            raise HTTPException(404, "whatsapp_outbox not found")
        before = dict(row)
        if before["status"] not in _PRE_SCHEDULE:
            raise HTTPException(409, "消息已进入插件排程流程，不能再编辑")
        data = before | {k: v for k, v in payload.model_dump(exclude_none=True).items()}
        try:
            clean = WOS.validate_payload(data)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        fields = ["recipient_name", "phone_e164", "message", "send_at_beijing", "mode"]
        changed = {f: clean[f] for f in fields if clean[f] != before.get(f)}
        if clean["content_hash"] != before.get("content_hash"):
            changed["content_hash"] = clean["content_hash"]
            changed["approval_status"] = "awaiting_approval"
            changed["approved_content_hash"] = None
            changed["approved_at"] = None
            changed["approved_by"] = None
            changed["status"] = "awaiting_approval"
        if not changed:
            return {"ok": True, "changed": 0, "item": _decode(_select_one(conn, outbox_id))}
        changed["updated_at"] = now_str()
        conn.execute(
            f"UPDATE whatsapp_outbox SET {', '.join(k+'=?' for k in changed)} WHERE id=?",
            [*changed.values(), outbox_id],
        )
        for field, value in changed.items():
            if field != "updated_at":
                SV.log_change(
                    conn, "whatsapp_outbox", outbox_id, field, before.get(field), value,
                    reason="WhatsApp 待发内容维护", actor=ACTOR,
                )
        conn.commit()
        return {"ok": True, "changed": len(changed) - 1, "item": _decode(_select_one(conn, outbox_id))}
    finally:
        conn.close()


@router.post("/whatsapp-outbox/{outbox_id}/approve")
def approve_whatsapp_outbox(outbox_id: str, payload: WhatsAppApprovalIn):
    conn = get_conn()
    try:
        row = _select_one(conn, outbox_id)
        if not row:
            raise HTTPException(404, "whatsapp_outbox not found")
        d = dict(row)
        _ensure_reply_context_current(conn, outbox_id)
        if d["status"] not in _PRE_SCHEDULE:
            raise HTTPException(409, "消息已进入排程流程")
        if d.get("customer_excluded") or d.get("customer_merged_into") or d.get("contact_do_not_send"):
            raise HTTPException(409, "客户/联系人当前禁止发送")
        if d.get("task_id") and d.get("task_status") != "open":
            raise HTTPException(409, f"关联待办已不是 open（当前 {d.get('task_status')}），不能继续批准")
        current = WOS.content_hash(d)
        if payload.expected_content_hash != current or d.get("content_hash") != current:
            raise HTTPException(409, "WhatsApp 内容已变化，请刷新后重新审核")
        now = now_str()
        conn.execute(
            """UPDATE whatsapp_outbox SET
                 status='approved',approval_status='approved',
                 content_hash=?,approved_content_hash=?,approved_at=?,approved_by=?,
                 error=NULL,needs_attention=0,updated_at=?
               WHERE id=?""",
            (current, current, now, payload.approved_by or "user", now, outbox_id),
        )
        SV.log_change(
            conn, "whatsapp_outbox", outbox_id, "approval_status",
            d.get("approval_status"), "approved",
            reason=f"人工批准 WhatsApp 版本 {current[:12]}", actor=payload.approved_by or "user",
        )
        conn.commit()
        return {"ok": True, "item": _decode(_select_one(conn, outbox_id))}
    finally:
        conn.close()


@router.post("/whatsapp-outbox/{outbox_id}/schedule")
def schedule_whatsapp_outbox(outbox_id: str, payload: WhatsAppDispatchIn):
    conn = get_conn()
    try:
        row = _select_one(conn, outbox_id)
        if not row:
            raise HTTPException(404, "whatsapp_outbox not found")
        d = dict(row)
        _ensure_reply_context_current(conn, outbox_id)
        if d["status"] == "scheduled" and d.get("bridge_task_id"):
            return {"ok": True, "existing": True, "item": _decode(row)}
        if d["status"] != "approved" or not WOS.approval_valid(d):
            raise HTTPException(409, "必须先人工批准当前 WhatsApp 版本")
        if payload.expected_content_hash != d.get("content_hash"):
            raise HTTPException(409, "WhatsApp 内容已变化，请刷新后重新批准")
        if d.get("customer_excluded") or d.get("customer_merged_into") or d.get("contact_do_not_send"):
            raise HTTPException(409, "客户/联系人当前禁止发送")
        if d.get("task_id") and d.get("task_status") != "open":
            raise HTTPException(409, f"关联待办已不是 open（当前 {d.get('task_status')}），禁止排程 WhatsApp")
        try:
            WOS.validate_send_at(d.get("send_at_beijing"))
            is_retry = bool(d.get("bridge_task_id") and d.get("bridge_request_hash"))
            if is_retry:
                result = WSC.retry_task(
                    bridge_task_id=d["bridge_task_id"],
                    request_hash=d["bridge_request_hash"],
                    scheduled_at_ms=WOS.scheduled_at_ms(d["send_at_beijing"]),
                )
            else:
                result = WSC.create_task(
                    external_id=outbox_id,
                    request_hash=d["content_hash"],
                    recipient_name=d["recipient_name"],
                    phone_e164=d["phone_e164"],
                    message=d["message"],
                    scheduled_at_ms=WOS.scheduled_at_ms(d["send_at_beijing"]),
                    mode=d["mode"],
                )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except WSC.WhatsAppSchedulerError as exc:
            detail = f"WhatsApp Scheduler 排程失败：{exc}"
            conn.execute(
                "UPDATE whatsapp_outbox SET error=?,needs_attention=1,updated_at=? WHERE id=?",
                (detail, now_str(), outbox_id),
            )
            NS.upsert_notification(
                conn, dedupe_key=f"wa-schedule-failed:{outbox_id}",
                kind="whatsapp_schedule_failed", severity="warning",
                title="WhatsApp Scheduler 排程失败", body=detail,
                customer_id=d.get("customer_id"),
            )
            conn.commit()
            raise HTTPException(503, detail) from exc
        bridge_id = result.get("id") or (d.get("bridge_task_id") if is_retry else None)
        if not bridge_id:
            raise HTTPException(502, "WhatsApp scheduler 未返回任务 ID")
        now = now_str()
        conn.execute(
            """UPDATE whatsapp_outbox SET status='scheduled',bridge_task_id=?,bridge_request_hash=?,
                 extension_task_id=?,extension_status=?,error=NULL,needs_attention=0,
                 scheduled_at=?,updated_at=? WHERE id=?""",
            (
                bridge_id, d.get("bridge_request_hash") or d["content_hash"], result.get("extensionTaskId"), result.get("extensionStatus"),
                now, now, outbox_id,
            ),
        )
        SV.log_change(
            conn, "whatsapp_outbox", outbox_id, "status", "approved", "scheduled",
            reason=(f"人工重新排程原 WhatsApp Bridge 任务 {bridge_id}" if is_retry
                    else f"调用本地 WhatsApp Scheduler 排程 {bridge_id}"), actor=ACTOR,
        )
        NS.resolve_notification(conn, f"wa-schedule-failed:{outbox_id}")
        if is_retry:
            _mark_retry_waiting_result(conn, d, send_at=d["send_at_beijing"], bridge_id=bridge_id)
        conn.commit()
        return {"ok": True, "bridge": result, "item": _decode(_select_one(conn, outbox_id))}
    finally:
        conn.close()


@router.post("/whatsapp-outbox/{outbox_id}/prepare-retry")
def prepare_whatsapp_retry(outbox_id: str, payload: WhatsAppPrepareRetryIn):
    """Set a new retry time and return a confirmed failed message to human approval."""
    conn = get_conn()
    try:
        row = _select_one(conn, outbox_id)
        if not row:
            raise HTTPException(404, "whatsapp_outbox not found")
        d = dict(row)
        if d.get("status") not in {"failed", "missed"}:
            raise HTTPException(409, "只有失败或已错过的 WhatsApp 任务可以准备重发")
        if d.get("sent_event_id"):
            raise HTTPException(409, "已有 CRM 发送事件，禁止准备重发")
        if not d.get("bridge_task_id"):
            raise HTTPException(409, "缺少原 Bridge 任务，不能安全重发")
        if d.get("extension_status") not in {"failed", "missed"}:
            raise HTTPException(409, "插件尚未明确确认失败，需先同步或核验实际发送结果")
        try:
            send_at = WOS.validate_send_at(payload.send_at_beijing)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        candidate = dict(d)
        candidate["send_at_beijing"] = send_at
        new_hash = WOS.content_hash(candidate)
        bridge_hash = d.get("bridge_request_hash") or d.get("content_hash")
        now = now_str()
        conn.execute(
            """UPDATE whatsapp_outbox SET send_at_beijing=?,content_hash=?,bridge_request_hash=?,
                 status='awaiting_approval',approval_status='awaiting_approval',
                 approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,
                 error=NULL,needs_attention=0,updated_at=? WHERE id=?""",
            (send_at, new_hash, bridge_hash, now, outbox_id),
        )
        SV.log_change(
            conn, "whatsapp_outbox", outbox_id, "status", d.get("status"), "awaiting_approval",
            reason=f"失败消息设置新重发时间 {send_at}；发送关键时间变化，等待用户重新审批", actor=ACTOR,
        )
        conn.commit()
        return {"ok": True, "item": _decode(_select_one(conn, outbox_id))}
    finally:
        conn.close()


@router.post("/whatsapp-outbox/{outbox_id}/reschedule")
def reschedule_whatsapp_outbox(outbox_id: str, payload: WhatsAppRescheduleIn):
    conn = get_conn()
    try:
        row = _select_one(conn, outbox_id)
        if not row:
            raise HTTPException(404, "whatsapp_outbox not found")
        d = dict(row)
        p1_provenance = None
        if bool(payload.p1_task_id) != bool(payload.p1_verification_id):
            raise HTTPException(409, "P1 来源必须同时提供 task_id 和 verification_id")
        if payload.p1_task_id and payload.p1_verification_id:
            try:
                p1_provenance = P1VS.validate_retry_provenance(
                    conn, task_id=payload.p1_task_id, verification_id=payload.p1_verification_id,
                    source_kind="whatsapp", source_ref_id=outbox_id,
                )
            except P1VS.VerificationError as e:
                raise HTTPException(409, str(e)) from e
        _ensure_reply_context_current(conn, outbox_id)
        if d["status"] not in {"failed", "missed"}:
            raise HTTPException(409, "只有失败或已错过的 WhatsApp 任务可以重新排程")
        if d.get("sent_event_id"):
            raise HTTPException(409, "该 WhatsApp 记录已经生成 CRM 发送事件，禁止重新排程以避免重复发送")
        if not WOS.approval_valid(d) or payload.expected_content_hash != d.get("content_hash"):
            raise HTTPException(409, "当前 WhatsApp 版本批准已失效，请重新审核")
        if d.get("customer_excluded") or d.get("customer_merged_into") or d.get("contact_do_not_send"):
            raise HTTPException(409, "客户/联系人当前禁止发送")
        if d.get("task_id") and d.get("task_status") != "open":
            raise HTTPException(409, f"关联待办已不是 open（当前 {d.get('task_status')}），禁止重新排程 WhatsApp")
        if not d.get("bridge_task_id"):
            raise HTTPException(409, "原插件任务不存在，不能安全重试")
        try:
            WOS.validate_send_at(payload.send_at_beijing)
            result = WSC.retry_task(
                bridge_task_id=d["bridge_task_id"],
                request_hash=d["content_hash"],
                scheduled_at_ms=WOS.scheduled_at_ms(payload.send_at_beijing),
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except WSC.WhatsAppSchedulerError as exc:
            detail = f"WhatsApp Scheduler 安全重排失败：{exc}"
            conn.execute(
                "UPDATE whatsapp_outbox SET error=?,needs_attention=1,updated_at=? WHERE id=?",
                (detail, now_str(), outbox_id),
            )
            NS.upsert_notification(
                conn, dedupe_key=f"wa-schedule-failed:{outbox_id}",
                kind="whatsapp_schedule_failed", severity="warning",
                title="WhatsApp Scheduler 安全重排失败", body=detail,
                customer_id=d.get("customer_id"),
            )
            conn.commit()
            raise HTTPException(503, detail) from exc
        now = now_str()
        conn.execute(
            """UPDATE whatsapp_outbox SET send_at_beijing=?,status='scheduled',
               extension_task_id=NULL,extension_status=NULL,error=NULL,needs_attention=0,
               scheduled_at=?,executed_at=NULL,updated_at=? WHERE id=?""",
            (payload.send_at_beijing, now, now, outbox_id),
        )
        SV.log_change(
            conn, "whatsapp_outbox", outbox_id, "status", d["status"], "scheduled",
            reason=f"人工重新排程 WhatsApp 原任务 {d['bridge_task_id']}，保持已批准内容版本不变",
            actor=ACTOR,
        )
        NS.resolve_notification(conn, f"wa-schedule-failed:{outbox_id}")
        _mark_retry_waiting_result(conn, d, send_at=payload.send_at_beijing, bridge_id=d.get("bridge_task_id"))
        if p1_provenance:
            SV.log_change(
                conn, "whatsapp_outbox", outbox_id, "p1_retry_provenance", None,
                f"{p1_provenance['task_id']}|{p1_provenance['verification_id']}",
                reason=(f"P1 安全重排来源：{p1_provenance['issue_key']}；核验结论 confirmed_not_sent；"
                        f"checked_at={p1_provenance['checked_at']}；checked_by={p1_provenance['checked_by']}"),
                actor=ACTOR,
            )
        conn.commit()
        return {"ok": True, "bridge": result, "item": _decode(_select_one(conn, outbox_id))}
    finally:
        conn.close()


@router.post("/whatsapp-outbox/{outbox_id}/cancel-schedule")
def cancel_whatsapp_schedule(outbox_id: str, payload: WhatsAppCancelIn):
    conn = get_conn()
    try:
        row = _select_one(conn, outbox_id)
        if not row:
            raise HTTPException(404, "whatsapp_outbox not found")
        d = dict(row)
        if d.get("status") != "scheduled" or not d.get("bridge_task_id"):
            raise HTTPException(409, "只有已进入 WhatsApp Scheduler 的 scheduled 消息可以取消")
        reason = str(payload.reason or "用户取消 WhatsApp Scheduler 定时任务").strip()
        try:
            result = WSC.cancel_task(
                bridge_task_id=d["bridge_task_id"],
                request_hash=d.get("content_hash"),
                reason=reason,
            )
        except WSC.WhatsAppSchedulerError as exc:
            detail = f"WhatsApp Scheduler 取消失败：{exc}"
            conn.execute(
                "UPDATE whatsapp_outbox SET needs_attention=1,error=?,updated_at=? WHERE id=?",
                (detail, now_str(), outbox_id),
            )
            NS.upsert_notification(
                conn,
                dedupe_key=f"wa-manual-cancel-failed:{outbox_id}",
                kind="whatsapp_cancel_failed", severity="warning",
                title="WhatsApp 定时任务取消失败",
                body=detail + "。未确认取消前不要假设该消息已停止。",
                customer_id=d.get("customer_id"),
            )
            conn.commit()
            raise HTTPException(409, detail) from exc

        state = str(result.get("state") or "")
        now = now_str()
        if state == "cancelled":
            conn.execute(
                """UPDATE whatsapp_outbox SET status='cancelled',approval_status='revoked',
                   approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,
                   extension_status='cancelled',needs_attention=0,error=NULL,updated_at=? WHERE id=?""",
                (now, outbox_id),
            )
            SV.log_change(
                conn, "whatsapp_outbox", outbox_id, "status", d.get("status"), "cancelled",
                reason=reason + "；Scheduler 已确认取消", actor=ACTOR,
            )
            NS.resolve_notification(conn, f"wa-manual-cancel-failed:{outbox_id}")
            NS.resolve_notification(conn, f"wa-stale-cancel-failed:{outbox_id}")
            NS.resolve_notifications_by_prefix(conn, f"stale-reply-draft:WhatsApp:{outbox_id}:")
            invalidated_followup = {"closed": False}
            if d.get("task_id"):
                invalidated_followup = IRT.reconcile_conditional_no_reply_task_after_dispatch_cancelled(
                    conn, d["task_id"], actor=ACTOR,
                )
        elif state == "cancel_requested":
            detail = "取消请求已提交到 Bridge，等待浏览器扩展确认；确认前任务仍按 scheduled 显示。"
            conn.execute(
                "UPDATE whatsapp_outbox SET needs_attention=1,error=?,updated_at=? WHERE id=?",
                (detail, now, outbox_id),
            )
            SV.log_change(
                conn, "whatsapp_outbox", outbox_id, "needs_attention",
                d.get("needs_attention"), 1,
                reason=reason + "；等待扩展取消确认", actor=ACTOR,
            )
        else:
            raise HTTPException(502, f"Scheduler 未返回可确认的取消状态：{result}")
        if state != "cancelled":
            invalidated_followup = {"closed": False}
        conn.commit()
        return {"ok": True, "scheduler": result, "invalidated_followup": invalidated_followup, "item": _decode(_select_one(conn, outbox_id))}
    finally:
        conn.close()


@router.post("/whatsapp-outbox/{outbox_id}/manual-resolution")
def manual_resolve_whatsapp(outbox_id: str, payload: WhatsAppManualResolutionIn):
    """Human fallback for a stuck result. Never sends/retries and never falsifies Bridge state."""
    try:
        result = WRS.manual_resolve(
            outbox_id,
            outcome=payload.outcome,
            sent_at=payload.sent_at_beijing,
            note=(payload.note or "").strip() or None,
            actor=ACTOR,
        )
    except KeyError as exc:
        raise HTTPException(404, "whatsapp_outbox not found") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    conn = get_conn()
    try:
        result["item"] = _decode(_select_one(conn, outbox_id))
    finally:
        conn.close()
    return result


@router.post("/whatsapp-outbox/{outbox_id}/sync-result")
def sync_whatsapp_result(outbox_id: str):
    try:
        result = WRS.sync_one(outbox_id)
    except KeyError as exc:
        raise HTTPException(404, "whatsapp_outbox not found") from exc
    except WSC.WhatsAppSchedulerError as exc:
        raise HTTPException(503, str(exc)) from exc
    conn = get_conn()
    try:
        result["item"] = _decode(_select_one(conn, outbox_id))
    finally:
        conn.close()
    return result


@router.post("/whatsapp-history/sync")
def sync_whatsapp_history(payload: WhatsAppHistorySyncIn):
    try:
        return WSC.create_history_job(
            phone_e164=payload.phone_e164, chat_title=payload.chat_title,
            limit=payload.limit, max_scrolls=payload.max_scrolls,
        )
    except WSC.WhatsAppSchedulerError as exc:
        raise HTTPException(503, str(exc)) from exc


@router.get("/whatsapp-history/jobs/{job_id}")
def get_whatsapp_history_job(job_id: str):
    try:
        return WSC.history_job(job_id)
    except WSC.WhatsAppSchedulerError as exc:
        raise HTTPException(503, str(exc)) from exc


@router.get("/whatsapp-history/{phone_e164}")
def get_whatsapp_history(phone_e164: str, limit: int = 50):
    try:
        return WSC.history_messages(phone_e164, limit=max(1, min(limit, 200)))
    except WSC.WhatsAppSchedulerError as exc:
        raise HTTPException(503, str(exc)) from exc


@router.get("/whatsapp-inbound/{inbound_id}/candidates")
def whatsapp_inbound_candidates(inbound_id: str, limit: int = 8):
    conn=get_conn()
    try:
        item=conn.execute("SELECT * FROM whatsapp_inbound WHERE id=?",(inbound_id,)).fetchone()
        if not item: raise HTTPException(404,"whatsapp_inbound not found")
        phone=''.join(ch for ch in str(item['phone_e164'] or '') if ch.isdigit())
        rows=conn.execute("""SELECT ct.id contact_id,ct.name contact_name,ct.role,ct.phone,ct.whatsapp,ct.email,
                   c.id customer_id,c.name customer_name,c.country
            FROM contacts ct JOIN customers c ON c.id=ct.customer_id
            WHERE c.excluded=0 AND c.merged_into IS NULL""").fetchall()
        scored=[]
        for r in rows:
            d=dict(r); reasons=[]; score=0
            for field,label in ((d.get('whatsapp'),'WhatsApp'),(d.get('phone'),'电话')):
                digits=''.join(ch for ch in str(field or '') if ch.isdigit())
                if digits and digits==phone: score=max(score,100); reasons=[f'{label}号码完全一致']; break
                # Last 7 digits is suggestion-only and intentionally never auto-confirms identity.
                if digits and len(phone)>=7 and len(digits)>=7 and digits[-7:]==phone[-7:]:
                    score=max(score,55); reasons.append(f'{label}末7位一致（仅候选）')
            if score: d.update(candidate_score=score,candidate_reasons=reasons); scored.append(d)
        scored.sort(key=lambda x:(-x['candidate_score'],x['customer_name'] or '',x['contact_name'] or ''))
        return {"items":scored[:max(1,min(limit,30))],"autoBindable":bool(scored and scored[0]['candidate_score']==100 and sum(1 for x in scored if x['candidate_score']==100)==1)}
    finally: conn.close()


@router.get("/whatsapp-inbound/contact-options")
def whatsapp_inbound_contact_options(q: str = "", limit: int = 30):
    conn=get_conn()
    try:
        term=(q or "").strip(); like=f"%{term}%"
        rows=conn.execute("""SELECT ct.id contact_id,ct.name contact_name,ct.role,ct.phone,ct.whatsapp,ct.email,
                   c.id customer_id,c.name customer_name,c.country
            FROM contacts ct JOIN customers c ON c.id=ct.customer_id
            WHERE c.excluded=0 AND c.merged_into IS NULL AND (?='' OR ct.id LIKE ? OR ct.name LIKE ? OR c.name LIKE ? OR ct.phone LIKE ? OR ct.whatsapp LIKE ? OR ct.email LIKE ?)
            ORDER BY CASE WHEN ct.is_primary=1 THEN 0 ELSE 1 END,c.name,ct.name LIMIT ?""",
            (term,like,like,like,like,like,like,max(1,min(limit,100)))).fetchall()
        return {"items":[dict(r) for r in rows]}
    finally: conn.close()


@router.get("/whatsapp-inbound/groups")
def list_whatsapp_inbound_groups(limit: int = 100, recent_per_group: int = 5):
    conn=get_conn()
    try:
        items=WHS.unmatched_identity_groups(
            conn,
            limit=max(1,min(limit,500)),
            recent_per_group=max(1,min(recent_per_group,20)),
        )
        return {
            "items": items,
            "counts": {
                "groups": len(items),
                "messages": sum(int(x.get("message_count") or 0) for x in items),
                "irrelevant_external": sum(
                    1 for x in items
                    if x.get("classification") == "irrelevant_external"
                ),
                "suspected_customer_reply": sum(
                    1 for x in items
                    if x.get("classification") == "suspected_customer_reply"
                ),
                "identity_conflict": sum(
                    1 for x in items
                    if x.get("classification") == "identity_conflict"
                ),
                "low_signal": sum(
                    1 for x in items if x.get("classification") == "low_signal"
                ),
                "attention_visible": sum(
                    1 for x in items if not x.get("hide_from_attention")
                ),
            },
            "read_only": True,
        }
    finally: conn.close()


@router.get("/whatsapp-inbound")
def list_whatsapp_inbound(match_status: Optional[str] = None, limit: int = 100):
    conn=get_conn()
    try:
        sql="SELECT * FROM whatsapp_inbound"; args=[]
        if match_status:
            sql += " WHERE match_status=?"; args.append(match_status)
        sql += " ORDER BY created_at DESC LIMIT ?"; args.append(max(1,min(limit,500)))
        return {"items":[dict(r) for r in conn.execute(sql,args).fetchall()]}
    finally: conn.close()


@router.post("/whatsapp-inbound/{inbound_id}/confirm")
def confirm_whatsapp_inbound(inbound_id: str, payload: WhatsAppInboundConfirmIn):
    try:
        return WHS.confirm_identity(inbound_id, payload.contact_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/whatsapp-history/{phone_e164}/import-inbound")
def import_whatsapp_history_inbound(phone_e164: str, limit: int = 200):
    try:
        return WHS.import_inbound(phone_e164, limit=max(1, min(limit, 200)))
    except WSC.WhatsAppSchedulerError as exc:
        raise HTTPException(503, str(exc)) from exc


@router.get("/whatsapp-scheduler/health")
def whatsapp_scheduler_health():
    try:
        return WSC.health()
    except WSC.WhatsAppSchedulerError as exc:
        raise HTTPException(503, str(exc)) from exc
