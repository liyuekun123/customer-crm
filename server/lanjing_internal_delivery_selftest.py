"""Narrow, fail-closed classification for the owner's transport self-test.

This is not a general development-mail policy bypass.  The self-test is
restricted to the existing dedicated test customer/contact and a fixed owner
mailbox; human approval and all transport identity gates remain mandatory.
"""
from __future__ import annotations

import json


def is_selftest(row):
    if (row.get('customer_id')!='CUS-0281' or
            row.get('contact_id')!='CON-0405' or
            row.get('to_addr','').strip().lower()!='liyuekunqd@gmail.com' or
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
                auth.get('addresses')==['liyuekunqd@gmail.com'] and
                json.loads(row.get('attachments_json') or '[]')==[])
    except (TypeError,ValueError,AttributeError):
        return False
