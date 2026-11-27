"""P3.4 automatic P1 transport verification.

Consumes the existing read-only p1_probe_service evidence and may only:
- repair an outbox to sent when authoritative sent evidence exists,
- record a structured P1 verification,
- reconcile/close the P1 attention task when the transport anomaly is resolved.

It never retries, reschedules, approves, cancels, or sends.
"""
from __future__ import annotations

import json
import os
import threading
from typing import Any

from db import get_conn, now_str
import crm_runtime_control as RUNTIME_CONTROL
import p1_probe_service as P1PROBE
import p1_verification_service as P1VS
import attention_task_sync as ATS
import email_result_service as ERS
import whatsapp_result_sync as WRS


ACTOR = "p1_auto_verifier"
_INTERVAL = max(15, int(os.environ.get("P1_AUTO_VERIFY_INTERVAL", "30")))
_ENABLED = os.environ.get("P1_AUTO_VERIFY_ENABLED", "1").strip().lower() in {"1", "true", "yes"}
_stop = threading.Event()
_thread: threading.Thread | None = None



def _open_p1_tasks(conn, limit: int) -> list[str]:
    return [
        r["id"] for r in conn.execute(
            """SELECT id FROM tasks
               WHERE status='open'
                 AND note LIKE '【系统高风险异常待处理】%'
               ORDER BY due_date,created_at,id
               LIMIT ?""",
            (max(1, min(int(limit or 50), 200)),),
        ).fetchall()
    ]


def _probe_signature(probe: dict[str, Any], conclusion: str) -> str:
    payload = {
        "conclusion": conclusion,
        "source_kind": probe.get("source_kind"),
        "source_ref_id": probe.get("source_ref_id"),
        "email_mcp_state": probe.get("email_mcp_state"),
        "smtp_status": probe.get("smtp_status"),
        "message_id": probe.get("message_id"),
        "bridge_state": probe.get("bridge_state"),
        "extension_status": probe.get("extension_status"),
        "crm_event_id": probe.get("crm_event_id"),
        "delivery_conclusion": probe.get("delivery_conclusion"),
        "strong_sent_evidence": probe.get("strong_sent_evidence") or [],
        "strong_not_sent_evidence": probe.get("strong_not_sent_evidence") or [],
        "conflict_evidence": probe.get("conflict_evidence") or [],
        "transport_error": probe.get("transport_error"),
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _latest_signature(conn, task_id: str) -> str | None:
    row = conn.execute(
        """SELECT conclusion,email_mcp_state,smtp_status,message_id,
                  bridge_state,extension_status,crm_event_id,evidence_json,note
           FROM p1_verifications
           WHERE task_id=?
           ORDER BY checked_at DESC,id DESC LIMIT 1""",
        (task_id,),
    ).fetchone()
    if not row:
        return None
    try:
        evidence = json.loads(row["evidence_json"] or "{}")
    except Exception:
        evidence = {}
    return str(evidence.get("auto_probe_signature") or "") or None


def _record_if_changed(
    conn, task_id: str, probe: dict[str, Any], conclusion: str, *,
    note: str,
) -> str | None:
    signature = _probe_signature(probe, conclusion)
    if _latest_signature(conn, task_id) == signature:
        row = conn.execute(
            """SELECT id FROM p1_verifications
               WHERE task_id=? ORDER BY checked_at DESC,id DESC LIMIT 1""",
            (task_id,),
        ).fetchone()
        return row["id"] if row else None
    evidence = {
        "source": "p1_auto_verifier",
        "auto_probe_signature": signature,
        "delivery_conclusion": probe.get("delivery_conclusion"),
        "strong_sent_evidence": probe.get("strong_sent_evidence") or [],
        "strong_not_sent_evidence": probe.get("strong_not_sent_evidence") or [],
        "conflict_evidence": probe.get("conflict_evidence") or [],
        "sent_mailbox_status": probe.get("sent_mailbox_status"),
        "recipient_results": probe.get("recipient_results") or [],
        "remote_source": probe.get("remote_source"),
        "transport_error": probe.get("transport_error"),
        "raw_probe_evidence": probe.get("evidence") or {},
    }
    item = P1VS.record(
        conn,
        task_id,
        conclusion=conclusion,
        email_mcp_state=probe.get("email_mcp_state"),
        smtp_status=probe.get("smtp_status"),
        message_id=probe.get("message_id"),
        bridge_state=probe.get("bridge_state"),
        extension_status=probe.get("extension_status"),
        crm_event_id=probe.get("crm_event_id"),
        evidence=evidence,
        note=note,
        checked_by=ACTOR,
        checked_at=now_str(),
    )
    return item.get("id")


def _email_sent_result(conn, ref: str, probe: dict[str, Any]) -> dict[str, Any]:
    remote = (probe.get("evidence") or {}).get("email_mcp") or {}
    if remote and str(remote.get("status") or "").lower() != "not_found":
        return dict(remote)
    row = conn.execute("SELECT * FROM email_outbox WHERE id=?", (ref,)).fetchone()
    if not row:
        raise KeyError(ref)
    d = dict(row)
    try:
        recipients = json.loads(d.get("recipient_results_json") or "[]")
    except Exception:
        recipients = []
    return {
        "external_id": ref,
        "status": (
            "sent_archive_failed"
            if str(d.get("archive_status") or "").lower() == "failed"
            and str(d.get("smtp_status") or "").lower() in {"sent", "partial"}
            else "sent"
        ),
        "smtp_message_id": d.get("smtp_message_id"),
        "sent_at": d.get("sent_at"),
        "smtp_status": d.get("smtp_status"),
        "archive_status": d.get("archive_status"),
        "recipient_results": recipients,
    }


def auto_verify_task(task_id: str, *, dry_run: bool = False) -> dict[str, Any]:
    conn = get_conn()
    try:
        probe = P1PROBE.probe(conn, task_id)
        kind = str(probe.get("source_kind") or "")
        ref = str(probe.get("source_ref_id") or "")
        delivery = str(probe.get("delivery_conclusion") or "uncertain")
        suggestion = str(probe.get("suggested_conclusion") or "pending")

        plan = {
            "task_id": task_id,
            "source_kind": kind,
            "source_ref_id": ref,
            "delivery_conclusion": delivery,
            "suggested_conclusion": suggestion,
            "dry_run": bool(dry_run),
            "probe": probe,
            "would_send": False,
            "would_retry": False,
            "would_reschedule": False,
        }
        if dry_run:
            if delivery == "confirmed_sent":
                plan["planned_action"] = "close_as_sent"
            elif delivery == "confirmed_not_sent":
                plan["planned_action"] = "record_not_sent_only"
            elif suggestion == "conflict":
                plan["planned_action"] = "record_conflict_keep_open"
            else:
                plan["planned_action"] = "record_pending_keep_open"
            return plan

        verification_id = None
        applied = None
        if delivery == "confirmed_sent":
            if kind == "email":
                result = _email_sent_result(conn, ref, probe)
                applied = ERS.apply_p1_authoritative_sent(
                    conn, ref, result, actor=ACTOR,
                )
                refreshed = conn.execute(
                    "SELECT crm_event_id FROM email_outbox WHERE id=?", (ref,)
                ).fetchone()
                if refreshed:
                    probe["crm_event_id"] = refreshed["crm_event_id"]
                verification_id = _record_if_changed(
                    conn, task_id, probe, "confirmed_sent",
                    note="P3.4 自动核验：权威 Email 证据确认已发送，已收口重复发送风险。",
                )
            elif kind == "whatsapp":
                raw = conn.execute(
                    "SELECT * FROM whatsapp_outbox WHERE id=?", (ref,)
                ).fetchone()
                if not raw:
                    raise KeyError(ref)
                row = dict(raw)
                remote = (probe.get("evidence") or {}).get("bridge") or {}
                sent_at = (
                    WRS._bj_from_ms(remote.get("executed_at"))
                    or row.get("executed_at")
                    or row.get("send_at_beijing")
                    or now_str()
                )
                applied = WRS._apply_sent_resolution(
                    conn, row,
                    sent_at=sent_at,
                    source="P3.4 自动发送状态核验",
                    reason="P3.4 权威 Bridge/Extension/CRM 证据确认 WhatsApp 已真实发送；收口重复发送风险。",
                    actor=ACTOR,
                    evidence={
                        "source": "p1_auto_verifier",
                        "bridge_state": probe.get("bridge_state"),
                        "extension_status": probe.get("extension_status"),
                        "strong_sent_evidence": probe.get("strong_sent_evidence") or [],
                        "remote": remote,
                    },
                )
                verification_id = applied.get("p1_verification_id")
            else:
                return {**plan, "ok": False, "error": "unsupported P1 source"}
            ATS.reconcile(conn)
            conn.commit()
            return {
                **plan,
                "ok": True,
                "applied": True,
                "action": "closed_confirmed_sent",
                "verification_id": verification_id,
                "transport_resolution": applied,
            }

        if delivery == "confirmed_not_sent":
            conclusion = (
                "cancel_confirmed"
                if suggestion == "cancel_confirmed"
                else "confirmed_not_sent"
            )
            verification_id = _record_if_changed(
                conn, task_id, probe, conclusion,
                note=(
                    "P3.4 自动核验：权威传输证据确认本次未发送；仅开放现有安全重排审查资格，未执行重排或发送。"
                    if conclusion == "confirmed_not_sent"
                    else "P3.4 自动核验：权威传输端确认已取消；仅做状态核验。"
                ),
            )
            conn.commit()
            return {
                **plan,
                "ok": True,
                "applied": True,
                "action": (
                    "verified_not_sent_retry_review_only"
                    if conclusion == "confirmed_not_sent"
                    else "verified_cancelled"
                ),
                "verification_id": verification_id,
            }

        conclusion = "conflict" if suggestion == "conflict" else "pending"
        verification_id = _record_if_changed(
            conn, task_id, probe, conclusion,
            note=(
                "P3.4 自动核验：证据冲突，保持 fail-closed；禁止重发。"
                if conclusion == "conflict"
                else "P3.4 自动核验：发送状态仍不确定，保持 fail-closed；禁止重发。"
            ),
        )
        conn.commit()
        return {
            **plan,
            "ok": True,
            "applied": bool(verification_id),
            "action": (
                "kept_open_conflict"
                if conclusion == "conflict"
                else "kept_open_uncertain"
            ),
            "verification_id": verification_id,
        }
    finally:
        conn.close()


def sync_all(*, dry_run: bool = False, limit: int = 50) -> dict[str, Any]:
    conn = get_conn()
    try:
        task_ids = _open_p1_tasks(conn, limit)
    finally:
        conn.close()
    items = []
    for task_id in task_ids:
        try:
            items.append(auto_verify_task(task_id, dry_run=dry_run))
        except Exception as exc:
            items.append({
                "task_id": task_id,
                "ok": False,
                "dry_run": bool(dry_run),
                "error": str(exc),
            })
    counts: dict[str, int] = {}
    for item in items:
        key = str(item.get("delivery_conclusion") or "error")
        counts[key] = counts.get(key, 0) + 1
    return {
        "ok": not any(x.get("ok") is False for x in items),
        "dry_run": bool(dry_run),
        "checked": len(items),
        "counts": counts,
        "items": items,
    }


def _loop() -> None:
    import release_drain as DRAIN
    while not _stop.wait(_INTERVAL):
        if not RUNTIME_CONTROL.automation_enabled():
            continue
        try:
            DRAIN.run("crm",sync_all,dry_run=False, limit=50)
        except Exception as exc:
            print("[p1-auto-verification]", exc)


def start() -> None:
    global _thread
    if not _ENABLED or (_thread and _thread.is_alive()):
        return
    _stop.clear()
    _thread = threading.Thread(
        target=_loop,
        name="crm-p1-auto-verification",
        daemon=True,
    )
    _thread.start()


def stop() -> None:
    _stop.set()
