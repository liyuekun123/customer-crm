"""Narrow, fail-closed classification for the owner's transport self-test.

This is not a general development-mail policy bypass.  The self-test is
restricted to the existing dedicated test customer/contact and a fixed owner
mailbox; human approval and all transport identity gates remain mandatory.
"""
from __future__ import annotations

import json

_SCOPE=('CUS-0281','CON-0405','liyuekunqd@gmail.com')


def is_selftest(row):
    customer,contact,address=_SCOPE
    if (row.get('customer_id')!=customer or
            row.get('contact_id')!=contact or
            str(row.get('to_addr') or '').strip().lower()!=address or
            str(row.get('cc') or '').strip() or
            row.get('sales_owner_user_id') not in (None,'usr_alex') or
            row.get('mailbox_account_id') not in (None,'mail_alex_lanjing') or
            not str(row.get('subject') or '').startswith((
                'CRM 4193 End-to-End Test #',
                '[SELF TEST] Lanjing CRM engagement tracking - ')) or
            row.get('reply_to_inbound_id') or row.get('in_reply_to')):
        return False
    try:
        metadata=json.loads(row.get('ai_metadata_json') or '{}')
        auth=metadata.get('manual_recipient_authorization',{})
        return (auth.get('source')=='crm_user_editor' and
                auth.get('addresses')==[address] and
                json.loads(row.get('attachments_json') or '[]')==[])
    except (TypeError,ValueError,AttributeError):
        return False

def evidence_errors(row,repository):
    """Preserve legacy SQLite scope; PG requires explicit frozen identity.

    This does not replace the independent active-owner/mailbox/signature,
    historical suppression, recipient and human approval checks.
    """
    if not is_selftest(row) or repository.dialect!="postgresql":
        return []
    if (row.get("sales_owner_user_id")!="usr_alex" or
        row.get("mailbox_account_id")!="mail_alex_lanjing" or
        not row.get("sender_identity_hash") or not row.get("signature_snapshot_hash")):
        return ["内部投递测试必须冻结本人邮箱与签名"]
    contact=repository.linked_contact(row["contact_id"])
    if (not contact or contact["customer_id"]!=row["customer_id"] or
        str(contact["email"] or "").strip().casefold()!=str(row["to_addr"]).strip().casefold() or
        contact["is_do_not_send"] or contact["verify_result"] in ("退信","无MX","语法非法","封禁")):
        return ["内部投递测试联系人证据无效或已禁止发送"]
    return []
