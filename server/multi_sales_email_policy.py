"""M6 next step: freeze owner and mailbox on freshly created email drafts.

Opt-in only; does not modify historical rows, send, approve or schedule.
A missing/unverified personal account leaves the draft review-only. Account
reassignment must be an explicit future operation that revokes approval.
"""
from __future__ import annotations

import os
import json
import sqlite3
from pathlib import Path

import email_outbox_service as EOS
import multi_sales_mailbox as MAIL
import multi_sales_identity as ID

# An on-disk cutover marker is an immediate fence, even if launchd env is stale.
STEP5_TRANSITION_HOLD = Path(__file__).resolve().parents[1] / 'runtime/step5_transition_hold.active'


def multi_mode_enabled() -> bool:
    return os.environ.get("CRM_MULTI_USER_AUTH", "0") == "1"


def native_employee_drafts_enabled() -> bool:
    """Native 4180 multi-user identity is independent of legacy M2 auth flag.

    Do not change the legacy Alex lane or grant send/schedule permissions.
    """
    return (os.environ.get("CRM_NATIVE_EMPLOYEE_ROUTING") == "1"
            and os.environ.get("CRM_ACTIVE_COMPANY") == "LANJING")


def legacy_alex_retired() -> bool:
    """After the signed 4193 cutover, NONE of the employees uses legacy 4192.

    This only locks down routing and binds *new* unapproved drafts; it
    never grants approval, SMTP access or migration of old approved rows.
    """
    if os.environ.get('CRM_ACTIVE_COMPANY') != 'LANJING':
        return False
    # Match launchd: interrupted or symlink markers also hold the old route.
    return (os.environ.get('CRM_4192_RETIRED') == '1'
            or STEP5_TRANSITION_HOLD.exists()
            or STEP5_TRANSITION_HOLD.is_symlink())


def _new_draft_owner(conn: sqlite3.Connection, customer_id: str,*,repository=None) -> str | None:
    row = repository.owner(customer_id) if repository else conn.execute("SELECT owner_user_id FROM customers WHERE id=?",
                       (customer_id,)).fetchone()
    return row[0] if row else None


def _native_personal_draft(conn: sqlite3.Connection, data: dict,*,repository=None) -> bool:
    if not native_employee_drafts_enabled():
        return False
    owner=_new_draft_owner(conn,data['customer_id'],repository=repository)
    return bool(owner and (owner!=ID.ALEX_ID or legacy_alex_retired()))


def ai_sender_context(conn: sqlite3.Connection, customer_id: str,*,repository=None) -> dict | None:
    """Authoritative employee identity for AI prompt and draft, no transport.

    Alex retains his old worker prompts. A native employee must have exactly
    one active owned default mailbox and a saved signature BEFORE AI is used.
    Not requiring SMTP-ready here is intentional: review drafts never send.
    """
    if not native_employee_drafts_enabled() and not multi_mode_enabled():
        return None
    if repository is not None and repository.conn is not conn:raise ValueError("Sender connection mismatch")
    owner_row=repository.owner(customer_id) if repository else None
    owner=(owner_row[0] if owner_row else None) if repository else _new_draft_owner(conn, customer_id)
    if not owner or (owner==ID.ALEX_ID and not legacy_alex_retired()):
        return None
    user = repository.sender_user(owner) if repository else conn.execute(
        "SELECT display_name,status FROM crm_users WHERE id=?", (owner,)
    ).fetchone()
    if not user or user["status"] != "active":
        raise MAIL.MailboxIdentityError("employee_sender_inactive")
    mailbox = MAIL.bound_mailbox(conn, owner, for_send=False,repository=repository)
    if (mailbox["permission"] != "owner" or mailbox["verification_status"] != "verified"
            or mailbox["company_id"] != "LANJING"):
        raise MAIL.MailboxIdentityError("employee_sender_mailbox_not_verified")
    signature = MAIL.signature_snapshot(conn, mailbox["id"],repository=repository)
    if not signature["signature_text"].strip() or not signature["signature_html"].strip():
        raise MAIL.MailboxIdentityError("employee_sender_signature_missing")
    return {"user_id": owner, "sender_display_name": user["display_name"],
            "sender_email": mailbox["address_normalized"],
            "mailbox_account_id": mailbox["id"],
            "signature_hash": signature["snapshot_hash"],
            "signature": signature}


def writer_identity(sender):
    """Original first-touch prompt identity, never a coworker's contact details."""
    import luoke_business_context as LBC
    company=dict(LBC.COMPANY)
    if sender:
        company.update(sender_name=sender["sender_display_name"],
                       sender_email=sender["sender_email"],
                       sender_tel="",sender_whatsapp="")
    return {"company_id":"LANJING","company_identity":company,
            "sender_identity":({"name":sender["sender_display_name"],
                                "email":sender["sender_email"],
                                "verified_owner_user_id":sender["user_id"]} if sender else {})}


def _personalized_legacy_copy(data,personal):
    """Pure original canonical signature conversion, shared by draft stores."""
    import luoke_business_context as LBC
    if data.get("reply_to_inbound_id") or data.get("in_reply_to"):
        return data
    old_signature = str(LBC.EMAIL_SIGNATURE_TEXT or "").strip()
    source = str(data.get("body_text") or "")
    existing_html = str(data.get("body_html") or "")
    if not old_signature or not source:
        return data
    suffix = "\n\n" + old_signature
    if not source.rstrip().endswith(suffix):
        return data
    # The old canonical renderer is a known lossless text->HTML projection.
    # Other rich HTML is preserved and must be manually re-signed.
    if existing_html != LBC.ensure_email_html_signature(source):
        return data
    authored = source.rstrip()[:-len(suffix)].rstrip()
    text = LBC.ensure_email_signature(authored, personal["signature_text"])
    html = LBC.ensure_email_html_signature(
        authored, personal["signature_text"], personal["signature_html"]
    )
    return {**data,"body_text":text,"body_html":html}


def _personalize_safe_legacy_draft(conn, data: dict, account_id: str,*,repository=None) -> dict:
    """Only re-render the exact original company-signature template.

    Never flatten a rich HTML reply, alter quotes/attachments, or rewrite an
    already approved/scheduled item. Nonmatching drafts stay human-review only.
    """
    import luoke_business_context as LBC
    try:
        personal = MAIL.signature_snapshot(conn, account_id,repository=repository.identity_store if repository else None)
    except MAIL.MailboxIdentityError:
        return data
    after=_personalized_legacy_copy(data,personal)
    if after is data:return data
    text,html=after["body_text"],after["body_html"]
    if repository:repository.freeze_copy(data["id"],text,html)
    else:conn.execute(
        """UPDATE email_outbox SET body_text=?,body_html=? WHERE id=?
           AND status IN ('draft','awaiting_approval') AND approved_at IS NULL""",
        (text,html,data["id"]),
    )
    return {**data,"body_text":text,"body_html":html}


def freeze_new_draft(conn: sqlite3.Connection, email_id: str,*,repository=None) -> dict:
    """Call inside same transaction as INSERT, before the first commit.

    This does NOT consider the current logged-in user as the sender. For
    inbound replies or generated followups, the customer owner is canonical.
    """
    row = repository.trial_parent(email_id) if repository else conn.execute("SELECT * FROM email_outbox WHERE id=?", (email_id,)).fetchone()
    if not row:
        raise MAIL.MailboxIdentityError("New email draft not found")
    data = dict(row)
    if repository and (data.get("reply_to_inbound_id") or data.get("in_reply_to")):raise PermissionError("Isolated new first-touch only")
    store=repository.identity_store if repository else None
    native_personal = _native_personal_draft(conn, data,repository=store)
    if not multi_mode_enabled() and not native_personal:
        return {"changed": False, "mode": "legacy_alex"}
    if data["status"] not in {"draft", "awaiting_approval"} or data.get("approved_at"):
        raise MAIL.MailboxIdentityError("Only a new, unapproved draft may bind sender identity")
    if data.get("mailbox_account_id") or data.get("sales_owner_user_id"):
        raise MAIL.MailboxIdentityError("Draft already has fixed identity; cannot auto-rebind")
    owner = store.owner(data["customer_id"]) if store else conn.execute("SELECT owner_user_id FROM customers WHERE id=?",
                         (data["customer_id"],)).fetchone()
    if not owner or not owner[0]:
        raise MAIL.MailboxIdentityError("Customer sales owner is missing")
    user_id = owner[0]
    # Preserve ownership even if a personal mailbox is not yet configured.
    # Such drafts stay review-only; no fallback to Alex is possible.
    if not native_personal:
        if repository:repository.freeze_owner(email_id,user_id)
        else:conn.execute("UPDATE email_outbox SET sales_owner_user_id=? WHERE id=?",
                     (user_id, email_id))
    account = None
    try:
        account = MAIL.bound_mailbox(conn, user_id, for_send=False,repository=store)
    except MAIL.MailboxIdentityError:
        if native_personal:
            raise MAIL.MailboxIdentityError(
                "Employee AI draft blocked: no authenticated owner mailbox")
        return {"changed": True, "ready": False, "owner_user_id": user_id,
                "reason": "No authorized default mailbox; draft is not sendable"}
    if native_personal and (account["permission"] != "owner"
                           or account["verification_status"] != "verified"):
        raise MAIL.MailboxIdentityError(
            "Employee AI draft blocked: mailbox ownership or identity unverified")
    if native_personal and data.get("ai_provider") in ("codex","http","antigravity"):
        # A verified employee's actual sender must have been present in the
        # prompt BEFORE provider generation, not inferred after the fact.
        try:
            metadata=json.loads(data.get("ai_metadata_json") or "{}")
            snap=metadata.get("sender_binding") or {}
        except (ValueError,TypeError,AttributeError):
            snap={}
        sig=MAIL.signature_snapshot(conn,account["id"],repository=store)
        if any((snap.get("user_id")!=user_id,
                snap.get("mailbox_account_id")!=account["id"],
                snap.get("signature_hash")!=sig["snapshot_hash"])):
            raise MAIL.MailboxIdentityError(
                "Employee AI draft blocked: provider sender snapshot missing or stale")
    # Convert only an untouched canonical company-signature draft to this
    # owner's independent signature before calculating its approval hash.
    data = _personalize_safe_legacy_draft(conn, data, account['id'],repository=repository)
    signature_hash = None
    transport_ready = False
    try:
        MAIL.bound_mailbox(conn, user_id, account["id"], for_send=True,repository=store)
        transport_ready = True
    except MAIL.MailboxIdentityError:
        pass
    try:
        signature_hash = MAIL.signature_snapshot(conn, account["id"],repository=store)["snapshot_hash"]
    except MAIL.MailboxIdentityError:
        if native_personal:
            raise MAIL.MailboxIdentityError(
                "Employee AI draft blocked: personal signature missing")
    if native_personal:
        # A reply cannot borrow a foreign employee's real Message-ID, and
        # noncanonical legacy HTML must never be rebranded by string replace.
        if user_id!=ID.ALEX_ID and ("Alex Li" in (data.get("subject") or "")
                                   or "Alex Li" in (data.get("body_text") or "")):
            raise MAIL.MailboxIdentityError(
                "Employee AI draft blocked: incorrect sender named in content")
        if data.get("reply_to_inbound_id"):
            inbound = conn.execute(
                "SELECT mailbox_account_id,customer_id FROM email_inbound WHERE id=?",
                (data["reply_to_inbound_id"],),
            ).fetchone()
            if not inbound or inbound[0] != account["id"] or inbound[1] != data["customer_id"]:
                raise MAIL.MailboxIdentityError(
                    "Employee AI reply blocked: parent mailbox mismatch")
        elif data.get("in_reply_to"):
            # Verify the original SENT conversation, not the internal
            # transport version. Legacy 4192 Alex and verified 4193 Alex
            # are the SAME sender address. Iris can never borrow either.
            mid=str(data["in_reply_to"]).strip()
            parents=conn.execute(
                """SELECT * FROM email_outbox
                   WHERE customer_id=? AND smtp_message_id=?""",
                (data["customer_id"],mid)).fetchall()
            prior=dict(parents[0]) if len(parents)==1 else {}
            native_match=bool(
                prior.get("mailbox_account_id")==account["id"]
                and prior.get("sales_owner_user_id")==user_id
                and prior.get("status") in ("sent","sent_archive_failed")
                and prior.get("sent_at")
                and prior.get("smtp_message_id")==mid
                and prior.get("contact_id")==data.get("contact_id")
                and prior.get("to_addr","").strip().casefold()==
                    str(data.get("to_addr") or "").strip().casefold())
            from multi_sales_sent_parent_proof import verified_legacy_alex_source
            legacy_match=verified_legacy_alex_source(
                conn,prior,customer_id=data["customer_id"],
                contact_id=data.get("contact_id"),
                to_addr=data.get("to_addr"),
                owner_user_id=user_id,mailbox_account_id=account["id"])
            if not (native_match or legacy_match):
                raise MAIL.MailboxIdentityError(
                    "Employee AI reply blocked: outbound parent sender/recipient mismatch")
        signature = MAIL.signature_snapshot(conn, account["id"],repository=store)
        if (signature["signature_text"] not in (data.get("body_text") or "")
                or signature["signature_html"] not in (data.get("body_html") or "")):
            raise MAIL.MailboxIdentityError(
                "Employee AI draft blocked: AI text not signed as employee")
    after = {
        **data, "sales_owner_user_id": user_id,
        "mailbox_account_id": account["id"],
        "sender_identity_hash": MAIL.sender_snapshot_hash(account),
        "signature_snapshot_hash": signature_hash,
    }
    new_hash = EOS.compute_content_hash(after)
    if repository:repository.freeze_identity(email_id,user_id,account["id"],after["sender_identity_hash"],signature_hash,new_hash)
    else:conn.execute(
        """UPDATE email_outbox SET sales_owner_user_id=?,mailbox_account_id=?,
           sender_identity_hash=?,signature_snapshot_hash=?,content_hash=?
           WHERE id=? AND status IN ('draft','awaiting_approval')
             AND approved_at IS NULL AND approved_content_hash IS NULL""",
        (user_id, account["id"], after["sender_identity_hash"], signature_hash,
         new_hash, email_id),
    )
    return {"changed": True, "ready": bool(signature_hash and transport_ready),
            "owner_user_id": user_id, "mailbox_account_id": account["id"],
            "content_hash": new_hash}


def approval_identity_errors(conn: sqlite3.Connection, row: dict,*,identity_repository=None,repository=None) -> list[str]:
    """Called by both human approval and dispatch, and never mutates records."""
    from multi_sales_sender_claim_guard import approval_errors as CLAIM_ERRORS
    claims=CLAIM_ERRORS(conn,row,repository=identity_repository)
    if claims:
        return claims
    # Native M6-40 keeps CRM_MULTI_USER_AUTH=0 for Alex's old router, while
    # Iris runs through a strictly signed ASGI employee scope in the *same*
    # 4180 process. Never interpret that compatibility flag as permission to
    # skip frozen identity checks for an employee-bound outbox row.
    if (not legacy_alex_retired() and not multi_mode_enabled()
            and not row.get("mailbox_account_id") and
            row.get("sales_owner_user_id") in (None,ID.ALEX_ID)):
        return []
    if not row.get("sales_owner_user_id") or not row.get("mailbox_account_id"):
        return ["邮件缺少已冻结的销售负责人或本人邮箱账号；不可批准或发送"]
    try:
        MAIL.validate_outbox_account(conn, row,repository=identity_repository)
        signature = MAIL.signature_snapshot(conn, row["mailbox_account_id"],repository=identity_repository)
    except MAIL.MailboxIdentityError as exc:
        return [f"发送身份未通过校验：{exc}"]
    # The previous global Alex signature must never be approved as Sales B.
    plain = str(row.get("body_text") or "")
    html = str(row.get("body_html") or "")
    if not plain and not html:
        return ["邮件正文为空"]
    if plain and (not signature["signature_text"].strip()
                  or signature["signature_text"] not in plain):
        return ["邮件纯文本尚未使用该员工独立签名，需更新草稿后重新审核"]
    if html and (not signature["signature_html"].strip()
                 or signature["signature_html"] not in html):
        return ["邮件 HTML 尚未使用该员工独立签名，需更新草稿后重新审核"]
    # The generic approval endpoint protects also orphan Provider-generated
    # follow-ups whose email_followup_generation pointer did not commit.
    # In-Reply-To alone is not proof of a same-recipient RFC conversation.
    if (row.get("in_reply_to") and not row.get("reply_to_inbound_id")
            and row.get("ai_provider") in ("codex","http","antigravity")
            and str(row.get("ai_prompt_version") or "").startswith(
                "customer-followup-")):
        import multi_sales_sent_parent_proof as PARENT_PROOF
        if not PARENT_PROOF.exact_parent(conn,row,repository=repository):
            return ["同收件人跟进的原邮件主题、Message-ID、签名或引用不一致；"
                    "禁止批准或发送，等待 CRM 线程自检恢复"]
    # Routing 4192→4193 does not break a real Alex conversation.
    # Reject incorrectly generated SAME-RECIPIENT follow-up drafts before
    # approval/dispatch even when their new subject looks commercially fine.
    try:
        metadata=json.loads(row.get("ai_metadata_json") or "{}")
    except (TypeError,ValueError):
        metadata={}
    if metadata.get("workflow")=="lanjing-four-touch-policy-v1":
        new_recipient=bool(metadata.get("historical_referral_recipient_switch"))
        if (metadata.get("is_followup") and
                metadata.get("original_sent_id") and
                not new_recipient and not row.get("reply_to_inbound_id") and
                not row.get("in_reply_to")):
            return ["同一 Alex 邮箱及收件人的历史跟进缺少原邮件 Message-ID / Re: 线程；"
                    "禁止批准，请按真实已发记录重新生成原线程跟进"]
        if new_recipient and not row.get("in_reply_to"):
            import first_touch_subject_policy as SUBJECT_POLICY
            if SUBJECT_POLICY.needs_supplier_rewrite(row.get("subject") or ""):
                return ["新联系人开发标题疑似采购方询盘；请改为澜晶产品供应标题"]
    return []

def authorized_approver(conn: sqlite3.Connection, actor_user_id: str, row: dict) -> dict:
    """Require actual employee binding; admin role alone is not mailbox access.

    Return the trusted display name for approved_by and the stable user_id for
    approved_by_user_id. Browser-supplied approved_by is not considered.
    """
    if not multi_mode_enabled():
        raise MAIL.MailboxIdentityError("Multi-user approval mode is not active")
    if not actor_user_id or not row.get("mailbox_account_id"):
        raise MAIL.MailboxIdentityError("Trusted operator and fixed mailbox required")
    result = conn.execute(
        """SELECT u.id,u.display_name,u.status,b.active,b.permission
           FROM crm_users u JOIN user_channel_bindings b ON b.user_id=u.id
           WHERE u.id=? AND b.account_id=?""",
        (actor_user_id,row["mailbox_account_id"]),
    ).fetchone()
    if (not result or result[2] != "active" or not result[3]
            or result[4] not in {"owner","delegate"}):
        raise MAIL.MailboxIdentityError("Approver is not authorized for this mailbox")
    return {"user_id":result[0],"display_name":result[1]}

