"""Park ambiguous SMTP timeout after durable + read-only IMAP verification.

This is NOT a send-success assertion, a delivery failure assertion, or a retry.
The original Message-ID, broker state, exception, and audit remain queryable.
"""
from __future__ import annotations

import json
import re
from typing import Any

from db import now_str

STATUS = "delivery_unconfirmed"
_AMBIGUOUS_TIMEOUT = re.compile(
    r"(?:read operation timed out|connection unexpectedly closed|"
    r"smtp.*timed out|server disconnected|connection reset)",
    re.I,
)


def qualifies(row: dict[str, Any], job: dict[str, Any],
              sent_by_id: dict[str, Any], sent_by_recipient: dict[str, Any]) -> list[str]:
    """All remote evidence is fail-closed: *no match* is not proof of no send."""
    errors: list[str] = []
    if row.get("status") != "failed" or row.get("smtp_status") != "failed":
        errors.append("CRM 不是 SMTP 失败状态")
    if row.get("sent_at") or row.get("crm_event_id"):
        errors.append("CRM 已有发送成功证据")
    if not _AMBIGUOUS_TIMEOUT.search(str(row.get("error") or "")):
        errors.append("不是 SMTP 连接超时或中断类的不确定结果")
    if not row.get("smtp_message_id"):
        errors.append("缺少原 SMTP Message-ID")
    if job.get("external_id") != row.get("id"):
        errors.append("Email MCP 外部编号不匹配")
    if job.get("status") != "failed" or job.get("smtp_status") != "failed":
        errors.append("Email MCP 不再处于匹配的失败状态")
    if job.get("sent_at") or job.get("archive_status") == "archived":
        errors.append("Email MCP 有发送成功/归档证据")
    if job.get("smtp_message_id") != row.get("smtp_message_id"):
        errors.append("SMTP Message-ID 与持久任务不一致")
    if not job.get("last_attempt_at"):
        errors.append("邮件服务没有记录 SMTP 尝试，不能进行投递结果复核")
    if (job.get("to_addr") or "").lower().strip() != (row.get("to_addr") or "").lower().strip():
        errors.append("SMTP 收件人不匹配")
    for source, record in (("Message-ID", sent_by_id), ("收件人", sent_by_recipient)):
        if record.get("ok") is not True or record.get("status") != "history_search":
            errors.append(f"已发送文件夹{source}只读查询未成功")
            continue
        if str(record.get("folder") or "").lower() != "sent":
            errors.append(f"{source}查询的不是已发送文件夹")
            continue
        try:
            match_count = int(record.get("total_matches") or 0)
        except (TypeError, ValueError):
            errors.append(f"已发送文件夹{source}返回的匹配数量异常")
            continue
        if match_count < 0:
            errors.append(f"已发送文件夹{source}返回的匹配数量异常")
            continue
        if source == "Message-ID":
            if match_count:
                errors.append("已发送文件夹存在本邮件的 Message-ID，需人工核实")
            continue

        # Earlier sent messages to the same recipient have DIFFERENT
        # Message-IDs and are not proof that this SMTP attempt was accepted.
        # If any header result is missing or truncated, retain the block.
        if match_count == 0:
            continue
        items = record.get("items")
        if (record.get("truncated") is True or not isinstance(items, list)
                or len(items) != match_count
                or int(record.get("returned") or len(items)) != match_count):
            errors.append("收件人历史邮件搜索结果不完整，无法区分本次邮件和旧邮件")
            continue
        current_mid = str(row.get("smtp_message_id") or "").strip().lower()
        for item in items:
            other_mid = str(item.get("message_id") or "").strip().lower() if isinstance(item, dict) else ""
            if not other_mid:
                errors.append("收件人历史邮件缺少 Message-ID，无法核对是否为本次发送")
                break
            if other_mid == current_mid:
                errors.append("收件人搜索中发现本次邮件的 Message-ID，需人工核实")
                break
    return errors


def park(conn, original: dict[str, Any], job: dict[str, Any],
         sent_by_id: dict[str, Any], sent_by_recipient: dict[str, Any],
         *, actor: str = "web") -> dict[str, Any]:
    """Convert repeated failed action to a locked, auditable uncertainty record."""
    from services import log_change

    latest_row = conn.execute("SELECT * FROM email_outbox WHERE id=?", (original["id"],)).fetchone()
    if not latest_row:
        raise ValueError("找不到原邮件")
    latest = dict(latest_row)
    if latest["status"] == STATUS:
        return {"ok":True,"changed":False,"id":original["id"],"status":STATUS,
                "sent":False,"retry":False}
    if latest["status"] != original["status"] or latest["content_hash"] != original["content_hash"]:
        raise ValueError("邮件在核验期间状态已改变，请刷新后再处理")
    errors = qualifies(latest, job, sent_by_id, sent_by_recipient)
    if errors:
        raise ValueError("无法安全标记为投递未确认："+"；".join(errors[:4]))
    try:
        meta=json.loads(latest.get("ai_metadata_json") or "{}")
    except (TypeError,ValueError):
        meta={}
    if not isinstance(meta,dict):
        meta={}
    checked_at=now_str()
    meta["delivery_uncertainty_review"]={
        "disposition":"no_automatic_retry",
        "result":"smtp_acceptance_unconfirmed",
        "checked_at_bj":checked_at,
        "broker_status":"failed",
        "broker_attempt_at":job.get("last_attempt_at"),
        "smtp_message_id":job.get("smtp_message_id"),
        "sent_imap_search_by_message_id":0,
        "sent_imap_search_by_recipient":int(sent_by_recipient.get("total_matches") or 0),
        "recipient_history_has_only_other_message_ids":True,
        "sent_folder_absence_is_not_non_delivery_proof":True,
        "same_external_id_must_never_be_reused":True,
    }
    changed=conn.execute(
        """UPDATE email_outbox SET status=?,needs_attention=0,
           approval_status='revoked',approved_content_hash=NULL,
           approved_by=NULL,approved_at=NULL,
           ai_metadata_json=?,updated_at=?
           WHERE id=? AND status='failed' AND content_hash=?""",
        (STATUS,json.dumps(meta,ensure_ascii=False),
         checked_at,latest["id"],latest["content_hash"])
    ).rowcount
    if changed != 1:
        raise ValueError("CRM 邮件状态在核验期间已变化")
    log_change(
        conn,"email_outbox",latest["id"],"status","failed",STATUS,
        reason=(
            "SMTP DATA/应答超时，邮件服务无成功确认，Sent 未找到本次 Message-ID；"
            "同一收件人的其他历史已发送邮件不能证明本邮件已投递。"
            "无法证明收件人未收到。撤销审批并永久阻止该编号重发，"
            "从重复失败待办移至独立投递未确认历史，保留原始报错与审计"
        ),
        actor=actor,
    )
    return {"ok":True,"changed":True,"id":latest["id"],"status":STATUS,
            "sent":False,"retry":False,"confirmation":"unavailable",
            "sent_folder_match_count":int(sent_by_recipient.get("total_matches") or 0),
            "note":"暂不重发；本次 Message-ID 在已发送夹未找到不代表未送达"}
