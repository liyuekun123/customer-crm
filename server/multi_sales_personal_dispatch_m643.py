"""Personal-email dispatch dry-run for the ONE formal CRM; NEVER sends/writes.

This is a strict source-of-truth preview of what Iris' signed request would
have to prove to 4193. Human approval and SMTP are NOT commissioned here.
"""
from __future__ import annotations

import json
import sqlite3

from fastapi import HTTPException

import email_outbox_service as EOS
import multi_sales_original_draft_m632 as DRAFT
import multi_sales_iris_dispatch_proof as PROOF
import multi_sales_original_approval_m634 as ORIGINAL_CHECK


def inspect(conn:sqlite3.Connection, uid:str, email_id:str, mode:str) -> dict:
    if mode not in ("send","schedule"):
        raise HTTPException(422,"只接受立即发送或定时发送两种模拟模式")
    row,mailbox=DRAFT._mine(conn,uid,email_id)
    digest=EOS.compute_content_hash(row)
    errors=[]

    def block(code,detail):
        if not any(item["code"]==code for item in errors):
            errors.append({"code":code,"message":detail})

    if (row.get("status") not in ("approved","scheduled") or
        row.get("approval_status")!="approved" or
        not row.get("approved_at") or
        row.get("approved_by_user_id")!=uid):
        block("human_approval_missing","当前邮件没有本人有效的人工批准记录")
    if (not row.get("content_hash") or row["content_hash"]!=digest or
        row.get("approved_content_hash")!=digest):
        block("content_hash_stale","实际正文版本与人工批准哈希不一致")
    if row.get("review_held_at"):
        block("review_held","邮件仍处于搁置状态")
    if (row.get("sent_at") or row.get("email_mcp_msgid") or
            row.get("smtp_message_id") or row.get("crm_event_id") or
            row.get("status") in ("sending","delivery_unconfirmed","failed",
                                   "cancelled","sent")):
        block("existing_dispatch_or_uncertain_delivery",
              "已有发件/排程或未知投递结果，必须先按同一 external_id 核验，不能再次派发")
    if mode=="schedule" and not row.get("send_at_beijing"):
        block("no_schedule_time","定时发送缺少已批准的北京时间")
    try:
        previous=ORIGINAL_CHECK.inspect(conn,uid,email_id,
                                         expected_content_hash=digest)
        if not previous["business_checks_passed"]:
            block("business_rules", "；".join(previous["blocking_reasons"][:6]))
    except (HTTPException,ValueError,sqlite3.Error) as exc:
        block("business_rules_unavailable","独立邮箱业务规则无法完成核验")
    # This transformation is *local* to the inspect function. It will never
    # be submitted to 4193. The real future dispatch path must prove the
    # same exact payload and frozen source at every handoff/SMTP stage.
    if not errors:
        try:
            payload=EOS.mcp_payload(row,include_schedule_time=mode=="schedule",conn=conn)
            payload["expected_sender"]=mailbox["address_normalized"]
            PROOF.verify(conn,payload,mode=mode)
        except (PROOF.ApprovalProofError,ValueError,KeyError,OSError) as exc:
            block("smtp_proof_failed",str(exc))
    return {"ok":True,"email_id":email_id,"mode":mode,
            "mailbox_address":mailbox["address_normalized"],
            "content_hash":digest,"status":row.get("status"),
            "approval_status":row.get("approval_status"),
            "send_at_beijing":row.get("send_at_beijing"),
            "frozen_sender":row.get("sender_identity_hash") is not None,
            "business_and_transport_proof_passed":not errors,
            "blocked_reasons":errors,
            "can_approve":False,"can_schedule":False,"can_send":False,
            "writes":False,"smtp_called":False,
            "release_state":"engineering_dry_run_not_commissioned"}
