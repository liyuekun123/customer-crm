"""Reconcile CRM WhatsApp outbox with the local browser scheduler bridge."""
from __future__ import annotations

import datetime
import os
import re
import threading
import time

import search as SEARCH
import services as SV
from db import IdGen, get_conn, now_str
from importers import common as C
import task_completion_service as TCS
import inbound_reply_task_service as IRT
import notification_service as NS
import p1_verification_service as P1VS
import attention_task_sync as ATS
import p1_retry_lifecycle as P1RL
import opportunity_signal_service as OSS
import commercial_progress_projector as CPP
import whatsapp_outbox_service as WOS
import whatsapp_scheduler_client as WSC
import prospect_whatsapp_lookup as PWL

def _project_commercial_event(conn, event_id: str | None) -> dict | None:
    if not event_id:
        return None
    conn.execute("SAVEPOINT commercial_progress_projection")
    try:
        out = CPP.project_event(conn, event_id, actor="whatsapp_result_projector")
        conn.execute("RELEASE SAVEPOINT commercial_progress_projection")
        return out
    except Exception as exc:
        conn.execute("ROLLBACK TO SAVEPOINT commercial_progress_projection")
        conn.execute("RELEASE SAVEPOINT commercial_progress_projection")
        return {"ok": False, "event_id": event_id, "error": str(exc)}


_INTERVAL = max(5, int(os.environ.get("WA_RESULT_SYNC_INTERVAL", "15")))
_ENABLED = os.environ.get("WA_RESULT_SYNC_ENABLED", "1").strip().lower() in {"1", "true", "yes"}
_stop = threading.Event()
_thread: threading.Thread | None = None

_WEB_TS_CN = re.compile(r"^(上午|下午|晚上|早上|中午|凌晨)\s*(\d{1,2}):(\d{2}),?\s*(\d{4})年(\d{1,2})月(\d{1,2})日$")
_HISTORY_RECHECK_MS = 120_000
_AUTO_MATCH_WINDOW_HOURS = 36


def _norm_text(value) -> str:
    return " ".join(str(value or "").replace("\u00a0", " ").split()).strip()


def _parse_web_timestamp_bj(value) -> datetime.datetime | None:
    """Parse WhatsApp Web's visible timestamp as browser-local Beijing time."""
    text = str(value or "").strip()
    if not text:
        return None
    m = _WEB_TS_CN.fullmatch(text)
    if m:
        part, hour, minute, year, month, day = m.groups()
        hour = int(hour)
        if part in {"下午", "晚上", "中午"} and hour < 12:
            hour += 12
        elif part in {"上午", "早上", "凌晨"} and hour == 12:
            hour = 0
        try:
            return datetime.datetime(int(year), int(month), int(day), hour, int(minute))
        except ValueError:
            return None
    for fmt in (
        "%I:%M %p, %m/%d/%Y", "%I:%M %p, %m/%d/%y",
        "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
    ):
        try:
            return datetime.datetime.strptime(text, fmt)
        except ValueError:
            pass
    return None


def _planned_bj(row: dict) -> datetime.datetime | None:
    try:
        return datetime.datetime.fromisoformat(str(row.get("send_at_beijing") or "")[:19])
    except ValueError:
        return None


def _cached_history_evidence(row: dict) -> dict:
    """Read cached WhatsApp history only. Never sends or mutates browser state."""
    try:
        history = WSC.history_messages(row.get("phone_e164") or "", limit=120)
    except WSC.WhatsAppSchedulerError as exc:
        return {"available": False, "error": str(exc), "matches": [], "sync": {}}
    planned = _planned_bj(row)
    matches = []
    seen = set()
    for message in history.get("messages") or []:
        if str(message.get("direction") or "").lower() not in {"out", "outbound"}:
            continue
        metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
        if metadata.get("deliveryFailed") or metadata.get("delivery_failed"):
            continue
        if _norm_text(message.get("text")) != _norm_text(row.get("message")):
            continue
        parsed = _parse_web_timestamp_bj(message.get("timestamp_text") or message.get("timestamp"))
        if planned and parsed and abs((parsed - planned).total_seconds()) > _AUTO_MATCH_WINDOW_HOURS * 3600:
            continue
        if planned and not parsed:
            continue
        key = (
            str(message.get("content_hash") or ""),
            str(message.get("timestamp_text") or message.get("timestamp") or ""),
            _norm_text(message.get("text")),
        )
        if key in seen:
            continue
        seen.add(key)
        matches.append({
            "message_key": message.get("message_key") or message.get("messageKey"),
            "timestamp_text": message.get("timestamp_text") or message.get("timestamp"),
            "content_hash": message.get("content_hash") or message.get("contentHash"),
            "parsed_bj": parsed.strftime("%Y-%m-%d %H:%M:%S") if parsed else None,
            "synced_at": message.get("synced_at"),
        })
    return {"available": True, "matches": matches, "sync": history.get("sync") or {}}


def _maybe_start_history_probe(row: dict, evidence: dict) -> str | None:
    """Best-effort read-only verification for stuck awaiting_confirmation states."""
    sync = evidence.get("sync") or {}
    last_sync = int(sync.get("last_sync_at") or 0)
    if last_sync and int(time.time() * 1000) - last_sync < _HISTORY_RECHECK_MS:
        return None
    try:
        job = WSC.create_history_job(
            phone_e164=row.get("phone_e164") or "",
            chat_title=row.get("recipient_name"),
            limit=80,
            max_scrolls=6,
        )
        return job.get("id")
    except WSC.WhatsAppSchedulerError:
        return None


def _open_p1_task(conn, outbox_id: str):
    return conn.execute(
        """SELECT * FROM tasks
           WHERE status='open' AND note LIKE '【系统高风险异常待处理】%'
             AND note LIKE ?
           ORDER BY created_at DESC,id DESC LIMIT 1""",
        (f"%异常键：whatsapp:{outbox_id}%",),
    ).fetchone()


def _record_p1_resolution(conn, row: dict, *, conclusion: str, event_id: str | None,
                          evidence: dict, note: str, actor: str) -> str | None:
    task = _open_p1_task(conn, row["id"])
    if not task:
        return None
    latest = conn.execute(
        "SELECT id,conclusion,crm_event_id FROM p1_verifications WHERE task_id=? ORDER BY checked_at DESC,id DESC LIMIT 1",
        (task["id"],),
    ).fetchone()
    if latest and latest["conclusion"] == conclusion and (latest["crm_event_id"] or None) == (event_id or None):
        return latest["id"]
    item = P1VS.record(
        conn, task["id"], conclusion=conclusion,
        bridge_state=evidence.get("bridge_state"),
        extension_status=evidence.get("extension_status"),
        crm_event_id=event_id,
        evidence=evidence,
        note=note,
        checked_by=actor,
    )
    return item.get("id")


def _apply_sent_resolution(conn, row: dict, *, sent_at: str, source: str,
                           reason: str, actor: str, evidence: dict | None = None) -> dict:
    event_id = row.get("sent_event_id")
    if not event_id:
        if row.get("task_id"):
            result = TCS.complete_send_task(
                conn, row["task_id"], create_event=True, sent_at=sent_at,
                channel="whatsapp", event_type="跟进", subject="WhatsApp 定时发送",
                body=row.get("message"), contact_id=row.get("contact_id"),
                update_status=_customer_status_after_wa(conn, row["customer_id"]),
                message_id=row.get("bridge_task_id"),
                source=source, actor=actor,
            )
            event_id = result.get("event_id")
        else:
            event_id = _create_sent_event_without_task(conn, row, sent_at)
    reply_tasks_closed = []
    if event_id:
        reply_result = IRT.close_reply_review_tasks_after_outbound(
            conn, row["customer_id"], outbound_event_id=event_id,
            outbound_at_bj=sent_at,
            opportunity_id=IRT.opportunity_id_for_task(conn, row.get("task_id"), customer_id=row["customer_id"]),
            actor=actor,
        )
        reply_tasks_closed = reply_result.get("closed", [])
    now = now_str()
    conn.execute(
        """UPDATE whatsapp_outbox
           SET status='sent',needs_attention=0,error=NULL,
               executed_at=COALESCE(executed_at,?),sent_event_id=COALESCE(sent_event_id,?),updated_at=?
           WHERE id=?""",
        (sent_at, event_id, now, row["id"]),
    )
    if row.get("status") != "sent":
        SV.log_change(
            conn, "whatsapp_outbox", row["id"], "status", row.get("status"), "sent",
            reason=reason, actor=actor,
        )
    p1_id = _record_p1_resolution(
        conn, row, conclusion="confirmed_sent", event_id=event_id,
        evidence=evidence or {}, note=reason, actor=actor,
    )
    opportunity_signal = OSS.on_outbound_sent(
        conn,
        task_id=row.get("task_id"),
        customer_id=row["customer_id"],
        event_id=event_id,
        sent_at=sent_at,
        channel="whatsapp",
        source_ref_id=row["id"],
        actor=actor,
    )
    commercial_projection = _project_commercial_event(conn, event_id)
    ATS.reconcile(conn)
    return {
        "status": "sent", "sent_event_id": event_id,
        "reply_tasks_closed": reply_tasks_closed, "p1_verification_id": p1_id,
        "opportunity_signal": opportunity_signal,
        "commercial_projection": commercial_projection,
    }


def resolve_from_cached_history(outbox_id: str, *, actor: str = "system") -> dict:
    """Close a stuck outbox only when conservative cached WhatsApp Web evidence matches."""
    conn = get_conn()
    try:
        raw = conn.execute("SELECT * FROM whatsapp_outbox WHERE id=?", (outbox_id,)).fetchone()
        if not raw:
            raise KeyError(outbox_id)
        row = dict(raw)
        if row.get("status") == "sent" and row.get("sent_event_id"):
            opportunity_signal = OSS.on_outbound_sent(
                conn,
                task_id=row.get("task_id"),
                customer_id=row["customer_id"],
                event_id=row.get("sent_event_id"),
                sent_at=row.get("executed_at") or row.get("send_at_beijing"),
                channel="whatsapp",
                source_ref_id=row["id"],
                actor=actor,
            )
            commercial_projection = _project_commercial_event(conn, row.get("sent_event_id"))
            conn.commit()
            return {
                "ok": True, "resolved": True, "status": "sent",
                "sent_event_id": row.get("sent_event_id"), "already": True,
                "opportunity_signal": opportunity_signal,
                "commercial_projection": commercial_projection,
            }
        evidence = _cached_history_evidence(row)
        matches = evidence.get("matches") or []
        if not matches:
            return {"ok": True, "resolved": False, "status": row.get("status"), "evidence": evidence}
        sent_at = matches[0].get("parsed_bj") or row.get("send_at_beijing") or now_str()
        audit = {
            "source": "whatsapp_web_history_resolution",
            "bridge_state": None,
            "extension_status": row.get("extension_status"),
            "exact_outbound_matches": matches,
            "history_sync": evidence.get("sync") or {},
        }
        result = _apply_sent_resolution(
            conn, row, sent_at=sent_at,
            source="WhatsApp Web 完整历史核验回写",
            reason="WhatsApp Web 完整历史中发现时间相近且正文完全一致的 outbound，确认已真实发送并收口。",
            actor=actor, evidence=audit,
        )
        conn.commit()
        return {"ok": True, "resolved": True, "history_evidence": True, **result}
    finally:
        conn.close()


def manual_resolve(outbox_id: str, *, outcome: str, sent_at: str | None = None,
                   note: str | None = None, actor: str = "web") -> dict:
    """Human final disposition for a stuck WhatsApp outbox. Never dispatches."""
    conn = get_conn()
    try:
        raw = conn.execute("SELECT * FROM whatsapp_outbox WHERE id=?", (outbox_id,)).fetchone()
        if not raw:
            raise KeyError(outbox_id)
        row = dict(raw)
        outcome = str(outcome or "").strip().lower()
        if outcome == "sent":
            raw_when = sent_at or row.get("executed_at") or row.get("send_at_beijing") or now_str()
            try:
                parsed_when = datetime.datetime.fromisoformat(str(raw_when).replace("T", " ")[:19])
            except ValueError as exc:
                raise ValueError("发送时间格式无效，请使用 YYYY-MM-DD HH:MM") from exc
            when = parsed_when.strftime("%Y-%m-%d %H:%M:%S")
            evidence = {
                "source": "manual_whatsapp_resolution",
                "bridge_state": None,
                "extension_status": row.get("extension_status"),
                "user_note": note or "",
            }
            result = _apply_sent_resolution(
                conn, row, sent_at=when,
                source="WhatsApp 人工确认已发送回写",
                reason="人工确认 WhatsApp 已真实发送；保留原 Bridge/Extension 状态作为审计。" + (f" 备注：{note}" if note else ""),
                actor=actor, evidence=evidence,
            )
            conn.commit()
            return {"ok": True, "manual": True, **result}
        if outcome == "not_sent":
            if row.get("sent_event_id") or row.get("status") == "sent" or str(row.get("extension_status") or "").lower() == "sent":
                raise ValueError("已有发送成功证据，不能人工改为未发送")
            now = now_str()
            conn.execute(
                """UPDATE whatsapp_outbox
                   SET status='cancelled',approval_status='revoked',
                       approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,
                       needs_attention=0,error=NULL,updated_at=?
                   WHERE id=?""",
                (now, outbox_id),
            )
            reason = "人工确认本次 WhatsApp 未发送并关闭当前 outbox；如需再次发送，必须重新生成/审批。" + (f" 备注：{note}" if note else "")
            SV.log_change(conn, "whatsapp_outbox", outbox_id, "status", row.get("status"), "cancelled",
                          reason=reason, actor=actor)
            evidence = {
                "source": "manual_whatsapp_resolution",
                "bridge_state": None,
                "extension_status": row.get("extension_status"),
                "user_note": note or "",
            }
            p1_id = _record_p1_resolution(
                conn, row, conclusion="confirmed_not_sent", event_id=None,
                evidence=evidence, note=reason, actor=actor,
            )
            NS.resolve_notification(conn, f"wa-manual-cancel-failed:{outbox_id}")
            NS.resolve_notification(conn, f"wa-stale-cancel-failed:{outbox_id}")
            NS.resolve_notifications_by_prefix(conn, f"stale-reply-draft:WhatsApp:{outbox_id}:")
            ATS.reconcile(conn)
            conn.commit()
            return {"ok": True, "manual": True, "status": "cancelled", "p1_verification_id": p1_id}
        raise ValueError("outcome must be sent or not_sent")
    finally:
        conn.close()


def _bj_from_ms(value) -> str | None:
    if value in (None, ""):
        return None
    try:
        dt = datetime.datetime.fromtimestamp(float(value) / 1000, tz=WOS.BJ)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _customer_status_after_wa(conn, customer_id: str) -> str:
    email_sent = conn.execute(
        "SELECT 1 FROM events WHERE customer_id=? AND channel='email' AND direction='out' LIMIT 1",
        (customer_id,),
    ).fetchone()
    return "已双渠道发送" if email_sent else "已发WhatsApp"


def _create_sent_event_without_task(conn, row: dict, sent_at: str) -> str | None:
    if row.get("sent_event_id"):
        return row["sent_event_id"]
    eid = C.add_event(
        conn, IdGen(conn, "events", "EVT"), row["customer_id"],
        channel="whatsapp", direction="out", event_type="跟进",
        occurred_at_bj=sent_at, subject="WhatsApp 定时发送",
        body=row.get("message"), contact_id=row.get("contact_id"),
        source="WhatsApp Scheduler 自动回写",
        message_id=row.get("bridge_task_id"),
    )
    if eid:
        SEARCH.index_events(conn, [eid])
        customer = conn.execute("SELECT status FROM customers WHERE id=?", (row["customer_id"],)).fetchone()
        new_status = _customer_status_after_wa(conn, row["customer_id"])
        conn.execute(
            "UPDATE customers SET status=?, last_touch_at=?, updated_at=? WHERE id=?",
            (new_status, sent_at, now_str(), row["customer_id"]),
        )
        if customer:
            SV.log_change(
                conn, "customers", row["customer_id"], "status", customer["status"], new_status,
                reason="WhatsApp Scheduler 确认发送", actor="system",
            )
    return eid


def sync_one(outbox_id: str) -> dict:
    conn = get_conn()
    try:
        raw = conn.execute("SELECT * FROM whatsapp_outbox WHERE id=?", (outbox_id,)).fetchone()
        if not raw:
            raise KeyError(outbox_id)
        row = dict(raw)
        if not row.get("bridge_task_id"):
            return {"ok": True, "changed": False, "status": row.get("status")}

        remote = WSC.task_by_external(outbox_id)
        ext_status = str(remote.get("extension_status") or "").strip() or None
        state = str(remote.get("state") or "").strip()
        extension_task_id = remote.get("extension_task_id")
        error = remote.get("error")
        executed_at = _bj_from_ms(remote.get("executed_at"))
        target = row.get("status")
        needs_attention = int(row.get("needs_attention") or 0)

        if ext_status == "sent":
            target, needs_attention, error = "sent", 0, None
        elif ext_status in {"failed", "missed"}:
            target, needs_attention = "failed", 1
            error = error or ("插件任务已错过" if ext_status == "missed" else "插件执行失败")
        elif ext_status == "cancelled":
            target, needs_attention, error = "cancelled", 0, None
        elif ext_status == "awaiting_confirmation":
            target, needs_attention = "awaiting_confirmation", 1
        elif ext_status == "running":
            target, needs_attention = "sending", 0
        elif state == "cancel_failed":
            target, needs_attention = row.get("status") or "scheduled", 1
            error = error or "客户新回复后，WhatsApp 旧任务自动取消失败；请人工核对"
        elif state == "cancel_requested":
            target, needs_attention = row.get("status") or "scheduled", 1
            error = error or "客户新回复后，WhatsApp 旧任务正在等待扩展取消确认"
        elif ext_status == "pending" or state in {"pending", "imported"}:
            target, needs_attention = "scheduled", 0

        history_evidence = None
        history_job_id = None
        if target == "awaiting_confirmation":
            history_evidence = _cached_history_evidence(row)
            matches = history_evidence.get("matches") or []
            if matches:
                sent_at = matches[0].get("parsed_bj") or row.get("send_at_beijing") or now_str()
                evidence = {
                    "source": "automatic_cached_whatsapp_history",
                    "bridge_state": state or None,
                    "extension_status": ext_status,
                    "exact_outbound_matches": matches,
                    "history_sync": history_evidence.get("sync") or {},
                }
                result = _apply_sent_resolution(
                    conn, row, sent_at=sent_at,
                    source="WhatsApp Web 历史证据自动回写",
                    reason="Bridge/Extension 发送结果未确认，但 WhatsApp Web 历史缓存中发现时间相近且正文完全一致的 outbound，自动收口为 sent。",
                    actor="system", evidence=evidence,
                )
                conn.commit()
                return {
                    "ok": True, "changed": True, "status": "sent",
                    "extension_status": ext_status, "remote_state": state,
                    "history_evidence": True,
                    "history_job_id": (history_evidence.get("sync") or {}).get("last_job_id"),
                    **result,
                }
            history_job_id = _maybe_start_history_probe(row, history_evidence)

        changed = (
            target != row.get("status")
            or extension_task_id != row.get("extension_task_id")
            or ext_status != row.get("extension_status")
            or error != row.get("error")
            or needs_attention != int(row.get("needs_attention") or 0)
            or (executed_at and executed_at != row.get("executed_at"))
        )

        sent_event_id = row.get("sent_event_id")
        sent_at = executed_at or (now_str() if target == "sent" else None)
        reply_tasks_closed = []
        invalidated_followup_task_closed = False
        if target == "sent" and not sent_event_id:
            if row.get("task_id"):
                result = TCS.complete_send_task(
                    conn, row["task_id"], create_event=True, sent_at=sent_at,
                    channel="whatsapp", event_type="跟进", subject="WhatsApp 定时发送",
                    body=row.get("message"), contact_id=row.get("contact_id"),
                    update_status=_customer_status_after_wa(conn, row["customer_id"]),
                    message_id=row.get("bridge_task_id"),
                    source="WhatsApp Scheduler 自动回写", actor="system",
                )
                sent_event_id = result.get("event_id")
            else:
                sent_event_id = _create_sent_event_without_task(conn, row, sent_at)
        if target == "sent" and sent_event_id and sent_at:
            reply_result = IRT.close_reply_review_tasks_after_outbound(
                conn, row["customer_id"], outbound_event_id=sent_event_id,
                outbound_at_bj=sent_at,
                opportunity_id=IRT.opportunity_id_for_task(conn, row.get("task_id"), customer_id=row["customer_id"]),
                actor="system",
            )
            reply_tasks_closed = reply_result.get("closed", [])

        if changed or sent_event_id != row.get("sent_event_id") or reply_tasks_closed:
            now = now_str()
            conn.execute(
                """UPDATE whatsapp_outbox
                   SET status=?, extension_task_id=?, extension_status=?, error=?,
                       needs_attention=?, executed_at=COALESCE(?,executed_at),
                       sent_event_id=COALESCE(?,sent_event_id), updated_at=?
                   WHERE id=?""",
                (
                    target, extension_task_id, ext_status, error, needs_attention,
                    executed_at, sent_event_id, now, outbox_id,
                ),
            )
            if target == "cancelled" and row.get("task_id"):
                reconcile = IRT.reconcile_conditional_no_reply_task_after_dispatch_cancelled(
                    conn, row["task_id"], actor="system",
                )
                invalidated_followup_task_closed = bool(reconcile.get("closed"))
            if target == "cancelled":
                conn.execute(
                    """UPDATE whatsapp_outbox SET approval_status='revoked',
                       approved_content_hash=NULL,approved_at=NULL,approved_by=NULL WHERE id=?""",
                    (outbox_id,),
                )
            if target != row.get("status"):
                SV.log_change(
                    conn, "whatsapp_outbox", outbox_id, "status",
                    row.get("status"), target,
                    reason=f"WhatsApp Scheduler 状态同步：{ext_status or state}", actor="system",
                )
            if state == "cancel_failed":
                NS.upsert_notification(
                    conn,
                    dedupe_key=f"wa-stale-cancel-failed:{outbox_id}",
                    kind="stale_reply_draft",
                    severity="warning",
                    title="客户有新回复，但旧 WhatsApp 定时任务取消失败",
                    body=(error or "请立即核对 WhatsApp Scheduler；未确认取消前不要假设旧消息已停止。"),
                    customer_id=row.get("customer_id"),
                )
            elif target == "cancelled":
                NS.resolve_notification(conn, f"wa-stale-cancel-failed:{outbox_id}")
                NS.resolve_notification(conn, f"wa-manual-cancel-failed:{outbox_id}")
                NS.resolve_notifications_by_prefix(conn, f"stale-reply-draft:WhatsApp:{outbox_id}:")
            p1_retry = None
            if target in {"sent", "failed", "cancelled"}:
                p1_retry = P1RL.apply_final_result(
                    conn, source_kind="whatsapp", source_ref_id=outbox_id, status=target,
                    event_id=sent_event_id, evidence=error or ext_status or state,
                )
            conn.commit()
        return {
            "ok": True, "changed": changed, "status": target,
            "extension_status": ext_status, "remote_state": state,
            "sent_event_id": sent_event_id,
            "history_probe_started": bool(history_job_id),
            "history_job_id": history_job_id,
            "reply_tasks_closed": reply_tasks_closed,
            "invalidated_followup_task_closed": invalidated_followup_task_closed,
            "p1_retry": p1_retry if 'p1_retry' in locals() else None,
        }
    finally:
        conn.close()


def sync_all() -> dict:
    conn = get_conn()
    try:
        ids = [
            r["id"] for r in conn.execute(
                """SELECT id FROM whatsapp_outbox
                   WHERE bridge_task_id IS NOT NULL
                     AND status IN ('scheduled','sending','awaiting_confirmation','failed')
                   ORDER BY updated_at"""
            )
        ]
    finally:
        conn.close()
    results = []
    for outbox_id in ids:
        try:
            results.append({"id": outbox_id, **sync_one(outbox_id)})
        except Exception as exc:
            results.append({"id": outbox_id, "ok": False, "error": str(exc)})
    return {
        "ok": not any(not x.get("ok") for x in results),
        "checked": len(results),
        "items": results,
    }


def _worker():
    import release_drain as DRAIN
    while not _stop.wait(_INTERVAL):
        try:
            DRAIN.run("crm",sync_all)
        except Exception as exc:
            print("[whatsapp-result-sync]", exc)
        try:
            DRAIN.run("crm",PWL.sync_pending)
        except Exception as exc:
            print("[whatsapp-phone-lookup-sync]", exc)


def start():
    global _thread
    if not _ENABLED or (_thread and _thread.is_alive()):
        return
    _stop.clear()
    _thread = threading.Thread(target=_worker, name="whatsapp-result-sync", daemon=True)
    _thread.start()


def stop():
    _stop.set()
