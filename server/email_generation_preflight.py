"""Read-only objective admission for native autonomous new email drafts.

Not a semantic writing gate or a send authorization. No external calls, no
outbox insertion, no contact mutation. Final transactional checks remain.
"""
from __future__ import annotations
import multi_sales_email_policy as SENDER
import lanjing_initial_outreach_service as FIRST
import approval_budget_service as BUDGET
import customer_lifecycle_service as LIFE
import lanjing_generic_recipient_review as GENERIC
import luoke_business_context as BRAND
import email_outbox_service as EOS


def new_first_touch(conn, customer, contact, *, parallel=False, check_generic=True, check_capacity=True, check_lifecycle=True, explicit_parallel_owner_action=False, repository=None):
    # Preserve legacy/test-only non-native pathways, whose separate gates
    # remain authoritative. The production LANJING path is native.
    if repository is not None:
        from postgres_recovery_draft_preflight import RecoveryDraftPort,RecoveryClaimPort,RecoverySwapPort
        if type(repository) not in (RecoveryDraftPort,RecoveryClaimPort,RecoverySwapPort) or repository.conn is not conn:
            raise PermissionError("Explicit isolated first-touch repository required")
        if not SENDER.native_employee_drafts_enabled():
            raise PermissionError("Native first-touch routing required")
    elif not SENDER.native_employee_drafts_enabled():return {"allowed":True}
    cid=str(customer.get("id") or "")
    def fail(reason,details=None):
        import ai_mail_validation_log as LOG
        if repository is None:
            LOG.record(conn,lane="objective_email_admission",stage="pre_provider",
                       reasons=[reason,*(details or [])],customer_id=cid,contact_id=contact.get("id"),calls=[])
        return {"allowed":False,"blocked":reason,"reasons":details or [reason],"provider_called":False}
    row=repository.customer(cid) if repository is not None else conn.execute("SELECT * FROM customers WHERE id=?",(cid,)).fetchone()
    if not row:return fail("pre_provider_customer_missing")
    fresh=dict(row)
    if not BUDGET.CONFIG.active_owner(conn,fresh.get("owner_user_id"),**({"repository":repository.provider_owner_store()} if repository is not None else {})):
        return fail("pre_provider_customer_owner_unready")
    if customer.get("owner_user_id") and customer["owner_user_id"]!=fresh["owner_user_id"]:
        return fail("pre_provider_customer_owner_changed")
    record=repository.writing_contact({"customer_id":cid,"selected_contact_id":contact.get("id")}) if repository is not None else conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=?",
                        (contact.get("id"),cid)).fetchone()
    if not record or str(record["email"] or "").strip().casefold()!=str(contact.get("email") or "").strip().casefold():
        return fail("pre_provider_contact_changed_or_missing")
    who=dict(record)
    import sales_recipient_policy as SALES_ROUTE
    if SALES_ROUTE.sales_address(conn,cid,who.get("email"),who,**({"repository":repository} if repository is not None else {})):return fail(SALES_ROUTE.REASON)
    contact_errors=FIRST._contact_errors(who)
    if contact_errors:return fail("pre_provider_contact_not_verified",contact_errors)
    import email_bounce_service as EBS
    if (str(who.get("email_status") or "").strip().lower() in {"bounce", "delivery_issue"}
            or EBS.has_blocking_bounce(conn, who.get("email") or "")):
        return fail("pre_provider_contact_bounced_or_delivery_issue")
    if check_lifecycle:
        life=LIFE.automatic_outreach_guard(conn,cid,**({"repository":repository.lifecycle} if repository is not None else {}))
        if not life["allowed"]:return fail(str(life.get("blocked") or "pre_provider_lifecycle_blocked"))
    import prospect_procurement_first_v3 as PROCUREMENT_STAGE
    procurement=({"allowed":True,"scoped":False} if explicit_parallel_owner_action else
                 PROCUREMENT_STAGE.admission(conn,cid,who,**({"repository":repository.procurement,"evidence":repository.identity} if repository is not None else {})))
    if not procurement["allowed"]:return fail(procurement["reason"])
    if check_generic and not procurement.get("scoped"):
        if repository is None:
            gate=GENERIC.before_new_cold_draft(conn,cid,who["email"])
        else:
            from postgres_recovery_draft_preflight import GenericPrewriteRequired
            try:gate=GENERIC.before_new_cold_draft(conn,cid,who["email"],repository=repository)
            except GenericPrewriteRequired:return fail("better_contact_requires_review",["generic_prewrite_ledger_write_required"])
        if not gate["allowed"]:return fail("better_contact_requires_review")
    if not parallel and (repository.active_first_touch_draft(cid) if repository is not None else FIRST._active_draft(conn,cid)):
        return fail("pre_provider_existing_active_draft")
    if check_capacity and not BUDGET.check(conn,"email",customer_id=cid,**({"repository":repository.approval_store()} if repository is not None else {}))["allowed"]:
        return fail("approval_cap_reached")
    try:
        sender=SENDER.ai_sender_context(conn,cid,**({"repository":repository.identity_store} if repository is not None else {}))
        if not sender:return fail("pre_provider_sender_identity_unready")
        sig=sender["signature"]
        probe="CRM signature preflight."
        mock={"mailbox_account_id":sender["mailbox_account_id"],
              "body_text":BRAND.ensure_email_signature(probe,sig["signature_text"]),
              "body_html":BRAND.ensure_email_html_signature(probe,sig["signature_text"],sig["signature_html"])}
        if not EOS.signature_payload_consistent(mock,conn=conn,**({"identity_repository":repository.identity_store} if repository is not None else {})):
            return fail("pre_provider_signature_payload_mismatch")
    except Exception:
        return fail("pre_provider_sender_identity_unready")
    import quickemailverification_service as QEV
    delivered=repository.first_touch_qev_snapshot(cid,who) if repository is not None else QEV.gate(conn,who["email"],customer_id=cid,
                       contact_id=who["id"],lane="first_touch")
    if not delivered["allowed"]:
        return fail(delivered["reason"])
    return {"allowed":True,"sender_binding":{k:sender[k] for k in
                ("user_id","mailbox_account_id","signature_hash")}}
