"""Invalidate reply drafts when a newer verified customer reply changes context.

Only AI reply drafts linked to a concrete inbound event are touched. Generic outreach and
follow-up drafts are outside this guard. Pre-dispatch drafts are cancelled locally; durable
scheduled jobs are cancelled through their transport when possible. Uncertain/running jobs
are never pretended cancelled: they stay active with needs_attention + a warning.
"""
from __future__ import annotations

import datetime
from typing import Any

from db import now_str
import email_mcp_client as EMC
import multi_sales_email_dispatch as PERSONAL_EMAIL
import notification_service as NS
import services as SV
import whatsapp_scheduler_client as WSC

_LOCAL_CANCELLABLE = {"draft", "awaiting_approval", "approved", "failed", "missed"}
_UNCERTAIN_ACTIVE = {"sending", "awaiting_confirmation"}


def _dt(value: Any) -> datetime.datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.datetime.fromisoformat(text[:19])
    except ValueError:
        return None


def _notify(conn, *, channel: str, customer_id: str, outbox_id: str,
            old_event_id: str, new_event_id: str, detail: str) -> None:
    NS.upsert_notification(
        conn,
        dedupe_key=f"stale-reply-draft:{channel}:{outbox_id}:{new_event_id}",
        kind="stale_reply_draft",
        severity="warning",
        title=f"客户有新回复，旧{channel}回复草稿需要核对",
        body=(
            f"待发记录 {outbox_id} 基于客户回复 {old_event_id}；随后收到更新的客户回复 {new_event_id}。"
            f"系统未把无法确认停止的外部任务假装成已取消。{detail}"
        ),
        customer_id=customer_id,
        outbox_id=outbox_id if channel == "Email" else None,
    )


def _cancel_local_email(conn, outbox: dict[str, Any], reason: str) -> None:
    now = now_str()
    conn.execute(
        """UPDATE email_outbox SET status='cancelled',approval_status='revoked',
           approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,
           needs_attention=0,error=?,updated_at=? WHERE id=?""",
        (reason, now, outbox["id"]),
    )
    SV.log_change(conn, "email_outbox", outbox["id"], "status", outbox.get("status"), "cancelled",
                  reason=reason, actor="system")


def _cancel_local_whatsapp(conn, outbox: dict[str, Any], reason: str) -> None:
    now = now_str()
    conn.execute(
        """UPDATE whatsapp_outbox SET status='cancelled',approval_status='revoked',
           approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,
           needs_attention=0,error=?,updated_at=? WHERE id=?""",
        (reason, now, outbox["id"]),
    )
    SV.log_change(conn, "whatsapp_outbox", outbox["id"], "status", outbox.get("status"), "cancelled",
                  reason=reason, actor="system")


def _mark_attention(conn, table: str, outbox: dict[str, Any], reason: str) -> None:
    conn.execute(
        f"UPDATE {table} SET needs_attention=1,error=?,updated_at=? WHERE id=?",
        (reason, now_str(), outbox["id"]),
    )


def _handle_email_outbox(conn, outbox: dict[str, Any], *, old_event_id: str,
                         new_event_id: str, customer_id: str) -> tuple[str, bool]:
    status = str(outbox.get("status") or "")
    reason = f"客户收到更新回复 {new_event_id}；原草稿上下文 {old_event_id} 已过期"
    if status in {"sent", "cancelled"}:
        return "terminal", False
    if status in _LOCAL_CANCELLABLE:
        _cancel_local_email(conn, outbox, reason)
        return "cancelled", False
    if status == "scheduled" and outbox.get("email_mcp_msgid"):
        try:
            result = PERSONAL_EMAIL.cancel(conn,outbox,outbox["email_mcp_msgid"])
            if str(result.get("status") or "") == "cancelled":
                _cancel_local_email(conn, outbox, reason + "；Email MCP 已取消定时任务")
                NS.resolve_notifications_by_prefix(conn, f"stale-reply-draft:Email:{outbox['id']}:")
                return "cancelled", False
        except EMC.EmailMCPError as exc:
            detail = f" Email MCP 取消失败：{exc}。"
        else:
            detail = f" Email MCP 返回未确认取消结果：{result}。"
        _mark_attention(conn, "email_outbox", outbox, reason + detail)
        _notify(conn, channel="Email", customer_id=customer_id, outbox_id=outbox["id"],
                old_event_id=old_event_id, new_event_id=new_event_id, detail=detail)
        return "attention", True
    if status in _UNCERTAIN_ACTIVE or status == "scheduled":
        detail = " 当前发送任务已进入运行/不可安全自动取消状态，请人工核对发送系统。"
        _mark_attention(conn, "email_outbox", outbox, reason + detail)
        _notify(conn, channel="Email", customer_id=customer_id, outbox_id=outbox["id"],
                old_event_id=old_event_id, new_event_id=new_event_id, detail=detail)
        return "attention", True
    return "ignored", False


def _handle_whatsapp_outbox(conn, outbox: dict[str, Any], *, old_event_id: str,
                            new_event_id: str, customer_id: str) -> tuple[str, bool, bool]:
    status = str(outbox.get("status") or "")
    reason = f"客户收到更新回复 {new_event_id}；原 WhatsApp 建议上下文 {old_event_id} 已过期"
    if status in {"sent", "cancelled"}:
        return "terminal", False, False
    if status in _LOCAL_CANCELLABLE:
        _cancel_local_whatsapp(conn, outbox, reason)
        return "cancelled", False, False
    if status == "scheduled" and outbox.get("bridge_task_id"):
        try:
            result = WSC.cancel_task(
                bridge_task_id=outbox["bridge_task_id"],
                request_hash=outbox.get("content_hash"), reason=reason,
            )
            state = str(result.get("state") or "")
            if state == "cancelled":
                _cancel_local_whatsapp(conn, outbox, reason + "；Scheduler 已确认取消")
                NS.resolve_notifications_by_prefix(conn, f"stale-reply-draft:WhatsApp:{outbox['id']}:")
                NS.resolve_notification(conn, f"wa-stale-cancel-failed:{outbox['id']}")
                return "cancelled", False, False
            if state == "cancel_requested":
                detail = " Scheduler 已登记取消请求，等待扩展确认。"
                _mark_attention(conn, "whatsapp_outbox", outbox, reason + detail)
                return "cancel_requested", True, True
            detail = f" Scheduler 返回未确认取消结果：{result}。"
        except WSC.WhatsAppSchedulerError as exc:
            detail = f" Scheduler 取消失败：{exc}。"
        _mark_attention(conn, "whatsapp_outbox", outbox, reason + detail)
        _notify(conn, channel="WhatsApp", customer_id=customer_id, outbox_id=outbox["id"],
                old_event_id=old_event_id, new_event_id=new_event_id, detail=detail)
        return "attention", True, False
    if status in _UNCERTAIN_ACTIVE or status == "scheduled":
        detail = " 当前 WhatsApp 任务已进入运行/不可安全自动取消状态，请立即人工核对。"
        _mark_attention(conn, "whatsapp_outbox", outbox, reason + detail)
        _notify(conn, channel="WhatsApp", customer_id=customer_id, outbox_id=outbox["id"],
                old_event_id=old_event_id, new_event_id=new_event_id, detail=detail)
        return "attention", True, False
    return "ignored", False, False


def reconcile_all_stale_reply_contexts(conn) -> dict[str, Any]:
    """Repair stale AI reply contexts that may have been missed while workers were offline.

    This is safe to run repeatedly. For each customer that has an active reply analysis/assist,
    the newest reliably timestamped real customer reply is treated as the current context anchor.
    ``invalidate_for_new_reply`` remains the single place that performs transport-safe cancellation.
    """
    customer_ids = {
        r[0] for r in conn.execute(
            """SELECT customer_id FROM email_reply_analysis WHERE status IN ('analyzed','needs_review')
               UNION
               SELECT customer_id FROM whatsapp_reply_assist WHERE status IN ('analyzed','needs_review')"""
        ).fetchall()
        if r[0]
    }
    totals = {
        "customersChecked": 0,
        "staleEmailAssists": 0, "staleWhatsAppAssists": 0,
        "emailDraftsCancelled": 0, "whatsappDraftsCancelled": 0,
        "whatsappCancellationRequested": 0, "needsAttention": [],
    }
    for customer_id in sorted(customer_ids):
        latest = conn.execute(
            """SELECT id,occurred_at_bj FROM events
               WHERE customer_id=? AND direction='in'
                 AND (event_type='客户回复' OR (channel='web_form' AND event_type='询价'))
                 AND COALESCE(occurred_at_bj,'')<>''
               ORDER BY occurred_at_bj DESC,id DESC LIMIT 1""",
            (customer_id,),
        ).fetchone()
        if not latest:
            continue
        totals["customersChecked"] += 1
        result = invalidate_for_new_reply(
            conn, customer_id, new_event_id=latest["id"], new_reply_at_bj=latest["occurred_at_bj"]
        )
        for key in (
            "staleEmailAssists", "staleWhatsAppAssists", "emailDraftsCancelled",
            "whatsappDraftsCancelled", "whatsappCancellationRequested",
        ):
            totals[key] += int(result.get(key) or 0)
        totals["needsAttention"].extend(result.get("needsAttention") or [])
    totals["needsAttention"] = sorted(set(totals["needsAttention"]))
    return totals


def invalidate_for_new_reply(conn, customer_id: str, *, new_event_id: str,
                             new_reply_at_bj: str | None) -> dict[str, Any]:
    """Invalidate older AI reply suggestions/drafts after a reliably newer customer reply."""
    new_dt = _dt(new_reply_at_bj)
    result = {
        "staleEmailAssists": 0, "staleWhatsAppAssists": 0,
        "emailDraftsCancelled": 0, "whatsappDraftsCancelled": 0,
        "needsAttention": [], "whatsappCancellationRequested": 0,
        "skippedNoTimestamp": not bool(new_dt),
    }
    if not new_dt:
        return result

    email_rows = conn.execute(
        """SELECT a.id assist_id,a.event_id,a.reply_outbox_id,e.occurred_at_bj,
                  o.*
           FROM email_reply_analysis a
           JOIN events e ON e.id=a.event_id
           LEFT JOIN email_outbox o ON o.id=a.reply_outbox_id
           WHERE a.customer_id=? AND a.event_id<>? AND a.status IN ('analyzed','needs_review')
             AND COALESCE(e.occurred_at_bj,'')<>'' AND e.occurred_at_bj<?""",
        (customer_id, new_event_id, new_reply_at_bj),
    ).fetchall()
    for raw in email_rows:
        row = dict(raw)
        conn.execute(
            "UPDATE email_reply_analysis SET status='stale',error=?,updated_at=? WHERE id=?",
            (f"newer_customer_reply:{new_event_id}", now_str(), row["assist_id"]),
        )
        result["staleEmailAssists"] += 1
        if row.get("reply_outbox_id") and row.get("status"):
            outcome, attention = _handle_email_outbox(
                conn, row, old_event_id=row["event_id"], new_event_id=new_event_id, customer_id=customer_id,
            )
            result["emailDraftsCancelled"] += int(outcome == "cancelled")
            if attention:
                result["needsAttention"].append(row["reply_outbox_id"])

    wa_rows = conn.execute(
        """SELECT a.id assist_id,a.event_id,a.reply_outbox_id,e.occurred_at_bj,
                  o.*
           FROM whatsapp_reply_assist a
           JOIN events e ON e.id=a.event_id
           LEFT JOIN whatsapp_outbox o ON o.id=a.reply_outbox_id
           WHERE a.customer_id=? AND a.event_id<>? AND a.status IN ('analyzed','needs_review')
             AND COALESCE(e.occurred_at_bj,'')<>'' AND e.occurred_at_bj<?""",
        (customer_id, new_event_id, new_reply_at_bj),
    ).fetchall()
    for raw in wa_rows:
        row = dict(raw)
        conn.execute(
            "UPDATE whatsapp_reply_assist SET status='stale',error=?,updated_at=? WHERE id=?",
            (f"newer_customer_reply:{new_event_id}", now_str(), row["assist_id"]),
        )
        result["staleWhatsAppAssists"] += 1
        if row.get("reply_outbox_id") and row.get("status"):
            outcome, attention, requested = _handle_whatsapp_outbox(
                conn, row, old_event_id=row["event_id"], new_event_id=new_event_id, customer_id=customer_id,
            )
            result["whatsappDraftsCancelled"] += int(outcome == "cancelled")
            result["whatsappCancellationRequested"] += int(requested)
            if attention:
                result["needsAttention"].append(row["reply_outbox_id"])

    result["needsAttention"] = sorted(set(result["needsAttention"]))
    return result
