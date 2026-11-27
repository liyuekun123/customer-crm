"""Evidence-bound treatment of a CRM-authored response to a first-party web inquiry.

A website form is an incoming customer-initiated message, not unsolicited
sales prospecting. Only exact, audited, same-customer/contact/manual drafts
may skip COLD first-touch copy rules and unknown-recipient-timezone gates.
All DNC, sender identity, recipient MX, human approval and no-duplicate-send
controls remain enforced elsewhere.
"""
from __future__ import annotations

from email.utils import getaddresses
import sqlite3

import email_outbox_service as EOS


def verified_manual_form_response(conn, row,*,repository=None) -> bool:
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    try:
        row=dict(row)
        if not row.get("id") or not row.get("task_id") or not row.get("customer_id") or not row.get("contact_id"):
            return False
        if row.get("reply_to_inbound_id") or row.get("in_reply_to") or row.get("references_json") not in (None, "", "[]"):
            return False
        if row.get("ai_provider") or row.get("ai_prompt_version"):
            return False
        if not EOS._verified_user_editor_origin(conn,row,repository=store):
            return False
        if row.get("cc") and getaddresses([row["cc"]]):
            return False
        recipients=EOS.recipient_addresses(row)
        if len(recipients)!=1:
            return False
        recipient=recipients[0].lower().strip()
        if not recipient or recipient.endswith("@luokechem.com"):
            return False
        # Human editor confirmation must cover the currently saved To+CC;
        # a forged subject or an old source task is never sufficient.
        from lanjing_initial_outreach_service import _manual_recipient_addresses
        if _manual_recipient_addresses(row)!={recipient}:
            return False
        task=store.form_task(row["task_id"])
        if not task or (task["customer_id"]!=row["customer_id"]
                       or task["task_type"]!="reply_review"
                       or task["trigger_type"]!="website_inquiry"
                       or not task["source_event_id"]):
            return False
        event=store.form_event(task["source_event_id"])
        if not event or (
            event["customer_id"]!=row["customer_id"]
            or event["contact_id"]!=row["contact_id"]
            or event["direction"]!="in"
            or event["channel"]!="web_form"
            or event["source"]!="lanjingchemical.com website form"
            or not str(event["message_id"] or "").startswith("website:")):
            return False
        contact=store.form_contact(row["customer_id"],row["contact_id"])
        if not contact or contact["is_do_not_send"] or str(contact["email"] or "").strip().lower()!=recipient:
            return False
        if contact["verify_result"] in ("退信","无MX","语法非法","封禁"):
            return False
        return True
    except (ValueError,TypeError,KeyError,IndexError,sqlite3.DatabaseError):
        return False
