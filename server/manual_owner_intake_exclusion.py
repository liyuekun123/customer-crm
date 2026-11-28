"""Explicit owner-authored email exception for a *soft intake* hold.

The imported customer's temporary "pending research, no AUTO mail" marker
is not consent withdrawal. Only a genuinely human-created, same-owner
CRM editor draft can ignore that one exact status marker. We never change
the customer record or its automatic-discovery eligibility.

This is NOT a general exclusion / do-not-contact override.
"""
from __future__ import annotations

SOFT_INTAKE_REASON="新接入客户待核验，禁止自动发信；人工确认准入后方可解除"
VERSION="manual-owner-soft-intake-exclusion-v1"
_STOPPED={"暂停","不再开发","无效联系人"}

def permitted(conn,row:dict,customer:dict|None,*,repository=None)->bool:
    if not customer or not int(customer.get("excluded") or 0):
        return False
    if (customer.get("exclude_reason")!=SOFT_INTAKE_REASON or
        customer.get("source_primary")!="Customer Intake" or
        customer.get("merged_into") or
        customer.get("status") in _STOPPED or
        (customer.get("stop_reason") or "").strip() or
        (customer.get("stop_note") or "").strip()):
        return False
    if (customer.get("lifecycle_state")=="do_not_contact" and
            customer.get("lifecycle_source") not in (None,"customer-lifecycle-v1")):
        return False
    if (not row.get("sales_owner_user_id") or
        row.get("sales_owner_user_id")!=customer.get("owner_user_id") or
        row.get("customer_id")!=customer.get("id")):
        return False
    import email_outbox_service as EOS
    if not EOS._verified_user_editor_origin(conn,row,repository=repository):
        return False
    # The exception is not a free pass for another recipient manually
    # substituted after creation. If changed, require another normal human
    # save of a verified draft; all separate MX/DNC checks still run.
    import json
    try:
        meta=json.loads(row.get("ai_metadata_json") or "{}")
        saved=meta["manual_recipient_authorization"]["addresses"]
        if not isinstance(saved,list) or not saved:
            return False
        current=set(EOS.recipient_addresses(row))
        if not current or not current.issubset({
                str(v).strip().casefold() for v in saved}):
            return False
    except (TypeError,ValueError,KeyError,AttributeError):
        return False
    return True
