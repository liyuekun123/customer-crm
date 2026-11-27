"""Read-only signed 4193 receipt overlay for overdue CRM scheduled cards.

Do not treat physical SMTP claims as delivery proof. Never mutate the CRM,
resubmit a job, or let a stale 4180 'scheduled' status advertise cancellation
after the one-use 4193 queue has reached an unknown terminal state.
"""
from __future__ import annotations
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import multi_sales_step4_transport as TRANSPORT

BJ=ZoneInfo("Asia/Shanghai")
TERMINAL_UNCERTAIN=frozenset(("delivery_unconfirmed",))


def annotate(conn,items,owner,*,now=None,reader=None,max_checks=4):
    if not owner or not isinstance(items,list):return 0
    clock=now or datetime.now(BJ)
    if clock.tzinfo is None:clock=clock.replace(tzinfo=BJ)
    reader=reader or TRANSPORT.receipt
    seen=0
    reported=0
    for item in items:
        if seen>=max_checks:break
        if (item.get("status")!="scheduled" or
            item.get("sales_owner_user_id")!=owner or
            not item.get("mailbox_account_id") or
            item.get("transport_job_account_id")!=item.get("mailbox_account_id") or
            not item.get("email_mcp_msgid") or
            not item.get("approved_content_hash") or
            item.get("approved_content_hash")!=item.get("content_hash")):
            continue
        try:
            due=datetime.fromisoformat(str(item.get("send_at_beijing") or "").replace("T"," "))
            if due.tzinfo is not None:continue
            if clock<=due.replace(tzinfo=BJ)+timedelta(minutes=1):continue
        except (TypeError,ValueError,OverflowError):continue
        seen+=1
        try:
            receipt=reader(conn,owner,item["id"])
        except Exception:
            # Never claim a physical failure from a network/receipt error.
            continue
        if not receipt.get("ok") or not receipt.get("found") or receipt.get("email_id")!=item["id"]:
            continue
        job=receipt.get("job")
        if not isinstance(job,dict) or job.get("external_id")!=item["id"]:
            continue
        if (job.get("request_hash")!=item["approved_content_hash"]
            or not TRANSPORT.same_beijing_instant(job.get("send_at_beijing"),item.get("send_at_beijing"))):
            continue
        state=str(job.get("status") or "")
        if state in TERMINAL_UNCERTAIN:
            item["remote_delivery_unconfirmed"]=True
            item["remote_delivery_evidence"]="4193_signed_one_use_receipt"
            item["remote_queue_status"]=state
            item["needs_attention_display"]=True
            item["cancel_available"]=False
            reported+=1
    return reported
