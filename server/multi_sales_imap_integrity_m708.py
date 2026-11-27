"""Check persisted IMAP receipt against its separately stored CRM event.

This verifies internal *consistency*, not a cryptographic server signature:
the historical source_hash is an unkeyed SHA-256. It detects partial record
tampering and wrong source-event linkage without adding a database column.
Do not describe this check as authenticating the IMAP server.
"""
from __future__ import annotations

import hashlib
import hmac
import re


class ReceiptIntegrityError(ValueError):
    pass


def _message_id(value):
    raw=str(value or "").strip()
    return raw[1:-1].strip().lower() if raw.startswith("<") and raw.endswith(">") else raw.lower()


def source_hash(folder,uidvalidity,uid,message_id):
    source=("email-inbound\n"+str(folder)+"\n"+str(uidvalidity)+"\n"+
            str(uid)+"\n"+_message_id(message_id)).encode("utf-8")
    return hashlib.sha256(source).hexdigest()


def check_linked_event(inbound,event,*,require_legacy_hash=False):
    """Verify all duplicated source values and the deterministic legacy digest."""
    if not event:
        raise ReceiptIntegrityError("CRM 入站事件不存在")
    recorded=str(event.get("source_hash") or "")
    # Private-mailbox event writers may use an unrelated source_hash format
    # (for example an event source ID) and format the customer timeline body
    # independently. Only the known legacy SHA-256 contract is checked here.
    # A future private receipt must have its own explicit versioned verifier.
    if not require_legacy_hash:
        return True
    if not event or str(event.get("message_id") or "").strip()!=str(
            inbound.get("message_id") or "").strip():
        raise ReceiptIntegrityError("CRM 入站事件 Message-ID 与原始邮件不一致")
    if str(event.get("subject") or "").strip()!=str(inbound.get("subject") or "").strip():
        raise ReceiptIntegrityError("CRM 入站事件主题与原始邮件不一致")
    if str(event.get("body") or "")!=str(inbound.get("body_text") or ""):
        raise ReceiptIntegrityError("CRM 入站事件正文与原始邮件不一致")
    if recorded or require_legacy_hash:
        if not re.fullmatch(r"[0-9a-f]{64}",recorded):
            raise ReceiptIntegrityError("CRM 入站事件缺少合法来源摘要")
        expected=source_hash(
            inbound.get("imap_folder"),inbound.get("imap_uidvalidity"),
            inbound.get("imap_uid"),inbound.get("message_id"))
        if not hmac.compare_digest(recorded,expected):
            raise ReceiptIntegrityError("CRM 入站事件与 IMAP UID 摘要不一致")
    return True
