"""One human approve click -> exact-hash local approval -> signed 4193 queue.

This orchestrates the EXISTING independently committed state machines. It is
not a new SMTP route and never retries an uncertain remote POST.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime,timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import httpx
from fastapi import HTTPException

import email_outbox_service as EOS
import email_local_hours_policy as HOURS
import multi_sales_original_draft_m632 as DRAFT
import multi_sales_personal_writer_m651 as WRITER
import multi_sales_personal_handoff_live_m652 as HANDOFF
import multi_sales_step4_transport as UNIFIED
import sqlite_connection_policy as SQLITE

_LOG = logging.getLogger(__name__)
_HUB_PREFLIGHT_STATS = {
    "immediate_ready": 0,
    "waited_and_recovered": 0,
    "rejected_unavailable": 0,
}


def _probe_4193_health() -> tuple[bool, str]:
    """Read-only check that 4193 is reachable and running current policy."""
    try:
        with httpx.Client(trust_env=False, timeout=2.0, follow_redirects=False) as client:
            res = client.get(UNIFIED.ENDPOINT + "/health")
        if res.status_code == 200:
            data = res.json()
            if (isinstance(data, dict) and data.get("ok") is True
                    and data.get("runtime_policy_current") is True
                    and not data.get("scheduler_paused_for_policy_reload")):
                return True, "ready"
            return False, "policy_reload_required"
        if res.status_code == 503:
            return False, "policy_reload_required"
        return False, f"http_{res.status_code}"
    except (httpx.HTTPError, ValueError, TypeError, OSError) as exc:
        return False, type(exc).__name__


def _ensure_4193_ready(
    hub_ready_fn=None,
    *,
    max_wait_seconds: float = 12.0,
    poll_interval: float = 0.75,
    sleep_fn=time.sleep,
) -> None:
    """Wait briefly for a momentary 4193 policy reload BEFORE approving in DB.

    Prevents a single-click approve+schedule from approving locally and then
    colliding with 4193 HTTP 503 policy_reload_required into `needs_reconcile`.
    """
    probe = hub_ready_fn or _probe_4193_health
    ok, reason = probe()
    if ok:
        _HUB_PREFLIGHT_STATS["immediate_ready"] += 1
        return
    deadline = time.monotonic() + max(0.0, float(max_wait_seconds))
    _LOG.warning("[one_click_schedule] 4193 not ready before approve (%s); waiting up to %.1fs", reason, max_wait_seconds)
    while time.monotonic() < deadline:
        sleep_fn(max(0.05, float(poll_interval)))
        ok, reason = probe()
        if ok:
            _HUB_PREFLIGHT_STATS["waited_and_recovered"] += 1
            _LOG.info("[one_click_schedule] 4193 recovered during pre-approve wait")
            return
    _HUB_PREFLIGHT_STATS["rejected_unavailable"] += 1
    _LOG.warning("[one_click_schedule] 4193 still unavailable after %.1fs (%s); refused before approval", max_wait_seconds, reason)
    if reason == "policy_reload_required":
        raise HTTPException(503, "4193 定时发信服务正在热重载策略，请 5 秒后重试；本次未批准、未排程，不会重复提交")
    raise HTTPException(503, "4193 定时发信服务暂不可用或正在重启，请稍后重试；本次未批准、未排程，不会重复提交")


def _read(database,uid,email_id):
    with closing(SQLITE.read_only(database,timeout=12,rows=True)) as conn:
        row,_mail=DRAFT._mine(conn,uid,email_id)
        return dict(row),conn.execute(
            """SELECT state,approved_content_hash,remote_msgid
               FROM personal_email_handoff_intents WHERE email_id=?""",
            (email_id,)).fetchone()


def _time_gate(database,uid,email_id,expected_hash):
    """Check the EXACT selected time *before* granting an approval."""
    with closing(SQLITE.read_only(database,timeout=12,rows=True)) as conn:
        row,_mail=DRAFT._mine(conn,uid,email_id)
        row=dict(row)
        digest=EOS.compute_content_hash(row)
        if (row.get("content_hash")!=digest or digest!=expected_hash):
            raise HTTPException(409,"邮件正文或计划时间版本已改变，请刷新审核")
        if row.get("review_held_at"):
            raise HTTPException(409,"已挂起邮件不能自动排程")
        raw=str(row.get("send_at_beijing") or "").strip()
        try:
            if not raw:raise ValueError("missing")
            when=datetime.fromisoformat(raw.replace("T"," "))
            if when.tzinfo is not None:raise ValueError("timezone")
        except (ValueError,TypeError,OverflowError) as exc:
            raise HTTPException(409,"必须先设置准确的北京时间再批准并排程") from exc
        now=datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
        if when<=now+timedelta(minutes=1):
            raise HTTPException(409,"设置的发送时间已过或不足一分钟，请更新发送时间并重新审核")
        errors=HOURS.plan_errors(conn,row,"schedule")
        if errors:
            raise HTTPException(409,"；".join(errors[:8]))
        return digest


def submit(database,uid,email_id,payload:DRAFT.ApprovalIn,*,transport=None,
           receipt_key=None,enqueue_key=None,hub_ready_fn=None):
    """Idempotent one-user-action orchestration, not one impossible DB+HTTP tx.

    An approved but unqueued outcome is clearly identified, never presented
    as success. Only a signed verified remote receipt yields scheduled=True.
    """
    WRITER._gate(handoff=True)
    HANDOFF._gate()
    WRITER._hash(payload.expected_content_hash)
    if payload.approved_by not in (None,uid):
        raise HTTPException(403,"只能由本人批准个人邮件")
    row,intent=_read(database,uid,email_id)
    digest=payload.expected_content_hash
    if row["status"]=="scheduled":
        if (intent and intent["state"]=="accepted"
                and intent["approved_content_hash"]==digest
                and row.get("content_hash")==digest
                and row.get("email_mcp_msgid")==intent["remote_msgid"]
                and EOS.approval_valid(row)):
            return {"ok":True,"approved":True,"scheduled":True,
                    "queue_state":"accepted","email_id":email_id,
                    "remote_msgid":intent["remote_msgid"],
                    "already_queued":True,"approved_content_hash":digest,
                    "email_sent":False}
        raise HTTPException(409,"已有定时排程但状态不一致，必须先核对 4193 回执")
    if row["status"] not in ("draft","awaiting_approval","approved"):
        raise HTTPException(409,"原邮件已发送或进入投递阶段，不可再次批准排程")
    _time_gate(database,uid,email_id,digest)
    # In live production (or when explicitly injected in tests), wait briefly
    # if 4193 is mid-reload BEFORE approving or creating any handoff intent.
    if hub_ready_fn is not None or (
        transport is None and os.environ.get("CRM_TEST_MODE") != "1"
    ):
        _ensure_4193_ready(hub_ready_fn=hub_ready_fn)
    if row["status"] in ("draft","awaiting_approval"):
        if intent:
            raise HTTPException(409,"未批准邮件已有远端意图，禁止重新提交")
        approval=WRITER.approve(
            database,uid,email_id,DRAFT.ApprovalIn(
                expected_content_hash=digest,approved_by=uid,
                reason=payload.reason,
                confirm_country_policy_exception=False))
        approved_digest=approval.get("approved_content_hash")
        WRITER._hash(approved_digest)
        if approved_digest!=digest:
            # The existing writer may safely rebind a byte-identical legacy
            # signature during approval. The NEW frozen hash is authoritative.
            approved_row,_=_read(database,uid,email_id)
            if (approved_row.get("approved_content_hash")!=approved_digest
                    or approved_row.get("approved_by_user_id")!=uid
                    or not EOS.approval_valid(approved_row)):
                raise HTTPException(409,"批准后内容摘要未能安全核实")
            digest=approved_digest
    else:
        if (not EOS.approval_valid(row)
                or row.get("approved_by_user_id")!=uid
                or row.get("approved_content_hash")!=digest):
            raise HTTPException(409,"原批准版本无效，须重新人工审核")

    # Only the first fully verified scheduled receipt may mark success.
    # Prepared intents can safely continue from the exact original hash.
    try:
        if intent and intent["state"] in ("in_flight","needs_reconcile"):
            result=HANDOFF.reconcile(
                database,uid,email_id,transport=transport,
                receipt_key=receipt_key)
        else:
            prepared=WRITER.prepare_handoff(database,uid,email_id,digest)
            if prepared.get("state")!="prepared":
                raise HTTPException(409,"定时交接意图未准备完成")
            result=HANDOFF.dispatch_once(
                database,uid,email_id,transport=transport,
                receipt_key=receipt_key,enqueue_key=enqueue_key)
    except HTTPException as exc:
        # An already committed approval is a real business state. Report
        # honestly; never retry an uncertain schedule attempt on exception.
        return {"ok":False,"approved":True,"scheduled":False,
                "queue_state":"blocked","email_id":email_id,
                "reason":str(exc.detail),"email_sent":False,
                "requires_manual_review":True}
    except Exception as exc:
        # Do not emit details from transport/SMTP internals.
        return {"ok":False,"approved":True,"scheduled":False,
                "queue_state":"unknown","email_id":email_id,
                "reason":"排程结果不确定："+type(exc).__name__,
                "email_sent":False,"requires_reconciliation":True}
    if (result.get("ok") is True and result.get("state")=="accepted"
            and not result.get("requires_delivery_reconciliation")):
        if not result.get("remote_msgid"):
            return {"ok":False,"approved":True,"scheduled":False,
                    "queue_state":"receipt_missing","email_id":email_id,
                    "email_sent":False,"requires_reconciliation":True}
        return {"ok":True,"approved":True,"scheduled":True,
                "queue_state":"accepted","email_id":email_id,
                "remote_msgid":result.get("remote_msgid"),
                "approved_content_hash":digest,"email_sent":False}
    return {"ok":False,"approved":True,"scheduled":False,
            "queue_state":result.get("state","unknown"),
            "email_id":email_id,"email_sent":False,
            "requires_reconciliation":bool(
                result.get("requires_reconciliation") or
                result.get("requires_delivery_reconciliation")),
            "requires_manual_review":result.get("state")=="prepared",
            "reason":(
                "4193 连接尚未确认队列提交，不能重复提交" if
                result.get("state")=="prepared" else
                "4193 入队回执尚未核实，系统禁止重复提交")}
