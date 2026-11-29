"""Copy a receipt-proven cancelled PERSONAL schedule to a new review-only ID.

Called inside the verified delivery writer's ONE local transaction. Never
contacts the broker, sends mail, changes the original's immutable sender or
reuses its durable external_id. Existing original mail editor remains shared.
"""
from __future__ import annotations

import json

import email_outbox_service as EOS
from db import IdGen,now_str


FIELDS=("id","customer_id","contact_id","task_id","reply_to_inbound_id",
    "in_reply_to","references_json","to_addr","cc","subject","body_text",
    "body_html","attachments_json","send_at_beijing","send_at_utc",
    "mailbox_account_id","sales_owner_user_id","created_by_user_id",
    "sender_identity_hash","signature_snapshot_hash","ai_provider","ai_model",
    "ai_prompt_version","ai_context_hash","ai_metadata_json",
    "status","approval_status","content_hash","created_at","updated_at")


def existing(conn,old,owner):
    for candidate in conn.execute("""SELECT id,status,ai_metadata_json,
                  mailbox_account_id,sales_owner_user_id FROM email_outbox
                  WHERE customer_id=? AND sales_owner_user_id=? ORDER BY id DESC""",
            (old["customer_id"],owner)):
        try:metadata=json.loads(candidate["ai_metadata_json"] or "{}")
        except (ValueError,TypeError):continue
        if (isinstance(metadata,dict)
                and metadata.get("supersedes_email_id")==old["id"]
                and metadata.get("restored_personal_cancelled_schedule") is True
                and candidate["mailbox_account_id"]==old["mailbox_account_id"]):
            return {"new_id":candidate["id"],"status":candidate["status"],
                    "already_exists":True,
                    "sent":candidate["status"] in ("sent","sent_archive_failed")}
    return None


def create(conn,old,owner):
    """The old row has been sealed as cancelled by a signed 4193 receipt."""
    if (old["status"]!="cancelled" or old["approval_status"]!="revoked"
            or old.get("approved_content_hash")
            or old.get("sales_owner_user_id")!=owner
            or not old.get("mailbox_account_id")
            or not old.get("email_mcp_msgid")
            or any(old.get(field) for field in
                   ("smtp_message_id","sent_at","crm_event_id"))):
        raise ValueError("Original personal schedule is not safely cancelled")
    from qev_delivery_policy import invalid_addresses,available
    if available(conn) and invalid_addresses(conn,old):
        return {"ok":True,"new_id":None,"status":"cancelled","already_exists":False,
                "sent":False,"skip_reason":"qev_invalid_requires_alternative_contact"}
    found=existing(conn,old,owner)
    if found:return {"ok":True,**found}
    if EOS.successful_sibling_dispatch(conn,old):
        return {"ok":True,"new_id":None,"status":"cancelled",
                "already_exists":False,"sent":False,
                "skip_reason":"same_task_already_dispatched"}
    try:meta=json.loads(old.get("ai_metadata_json") or "{}")
    except (ValueError,TypeError):meta={}
    if not isinstance(meta,dict):meta={}
    meta.update({"supersedes_email_id":old["id"],
                 "restored_personal_cancelled_schedule":True,
                 "new_manual_approval_required":True})
    candidate={key:old.get(key) for key in FIELDS}
    candidate.update({"id":IdGen(conn,"email_outbox","EML").next(),
       "status":"awaiting_approval","approval_status":"awaiting_approval",
       "created_at":now_str(),"updated_at":now_str(),
       "ai_metadata_json":json.dumps(meta,ensure_ascii=False)})
    # The predecessor's own open pixel belongs to its immutable EML ID.
    # A successor is a new mail identity; never copy that pixel into a new
    # pending review HTML body. Only ledger-proven source pixels are removed.
    import email_engagement_service as ENG
    sanitized, removed = ENG.clean_verified_cancelled_clone_pixels(
        conn,old["id"],old["customer_id"],str(candidate.get("body_html") or ""))
    candidate["body_html"] = sanitized
    if removed:
        meta["cancelled_predecessor_tracking_pixels_stripped"] = removed
        candidate["ai_metadata_json"] = json.dumps(meta,ensure_ascii=False)
    # Do not silently reschedule an expired job. Preserve exact authored
    # words, attachments, RFC parents, and the original employee sender.
    if str(candidate.get("send_at_beijing") or "")[:16]<=now_str()[:16]:
        candidate["send_at_beijing"]=None
        candidate["send_at_utc"]=None
    candidate["content_hash"]=EOS.compute_content_hash(candidate)
    conn.execute(
        f"INSERT INTO email_outbox({','.join(FIELDS)}) VALUES({','.join('?' for _ in FIELDS)})",
        tuple(candidate.get(key) for key in FIELDS))
    # A restored personal cancellation remains the same first-touch task,
    # but the CRM intake trial must follow the newest review-only ID. Keeping
    # it on the cancelled parent makes automatic quality remediation and
    # task ownership appear stale. This transition cannot approve or send.
    if old.get("task_id") and old.get("contact_id"):
        n=conn.execute("""UPDATE crm_intake_trial_jobs
            SET outbox_id=?,updated_at=?
            WHERE customer_id=? AND stage='awaiting_approval'
              AND outbox_id=? AND contact_id=?
              AND EXISTS(SELECT 1 FROM tasks
                  WHERE id=? AND customer_id=? AND status='open'
                    AND task_type='first_touch')""",
            (candidate["id"],now_str(),old["customer_id"],old["id"],
             old["contact_id"],old["task_id"],old["customer_id"])).rowcount
        if n:
            import services as SV
            SV.log_change(conn,"crm_intake_trial_jobs",old["customer_id"],
                "cancelled_review_successor",old["id"],candidate["id"],
                reason=("已核验4193取消并由本人继续人工复核；保持任务指向最新待审稿，"
                        "旧稿封存，不继承审批、排程和发送权限"),
                actor="personal_delivery_reconciler")
    import sales_recipient_policy as POLICY
    if POLICY.errors(conn,candidate):
        import services as SV
        stamp=now_str()
        conn.execute("UPDATE email_outbox SET review_held_at=?,updated_at=? WHERE id=?",(stamp,stamp,candidate["id"]))
        SV.log_change(conn,"email_outbox",candidate["id"],"review_held_at",None,stamp,
                      reason=POLICY.MESSAGE,actor="recipient_purpose_recovery")
    return {"ok":True,"new_id":candidate["id"],"status":"awaiting_approval",
            "already_exists":False,"sent":False,
            "approved":False,"scheduled":False}
