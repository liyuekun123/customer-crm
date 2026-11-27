"""Channel-independent V2 communication intent policy.

Consumes snapshot + read-only stage projection. It never grants send permission
or manufactures an alternative followup date, quote, product or thread ID.
"""
from __future__ import annotations
import communication_stage_projector as STAGE

VERSION="strategy_decision_v1"


def decide(snapshot:dict, *, channel="email", as_of=None) -> dict:
    if channel not in ("email","whatsapp","linkedin"):
        raise ValueError("unsupported_communication_channel")
    state=STAGE.project(snapshot,as_of=as_of)
    stage=state["stage"]
    person=snapshot.get("contact") or {}
    role=person.get("normalized_role") or "unconfirmed"
    codes=[x["code"] for x in (snapshot.get("supplier_options") or [])[:2]]
    if stage!="FIRST_TOUCH":
        # A code in a real SMTP sent email or matched buyer reply may be
        # referenced as historical conversation context only, never as
        # a new verified supply option or guaranteed buyer purchase.
        past=snapshot.get("timeline") or {}
        codes=list(dict.fromkeys(codes+list(past.get("historical_sent_codes") or [])
            +list(past.get("historical_inbound_codes") or [])))
    blockers=list(state.get("blockers") or [])
    for conflict in snapshot.get("evidence_conflicts") or []:
        if conflict.get("requires_review"):
            blockers.append("evidence_conflict:"+str(conflict.get("code") or "unknown"))
    reason=list(state.get("reason_codes") or [])
    if channel=="linkedin" and not person.get("employment_current_verified"):
        blockers.append("linkedin_current_employment_not_verified")
    if person and person.get("is_do_not_send"):
        blockers.append("contact_do_not_send")
    if not person:
        blockers.append("recipient_not_selected")
    if channel=="email" and person and not person.get("email_verified"):
        blockers.append("recipient_email_not_verified")
    actions={
        "FIRST_TOUCH":"introduce_relevant_supply",
        "FOLLOWUP_PENDING":"wait_for_due",
        "NO_REPLY_D7":"brief_reminder",
        "NO_REPLY_D15":"focused_application_followup",
        "NO_REPLY_D30":"low_pressure_final_followup",
        "QUIET_REVIEW_D90":"internal_low_frequency_review",
        "REPLIED_CLARIFY":"respond_to_buyer",
        "RFQ_QUOTE":"answer_rfq_with_verified_terms",
        "SAMPLE_TRIAL":"confirm_sample_milestone",
        "NEGOTIATION":"resolve_confirmed_commercial_blocker",
        "REFERRAL_ROTATION":"validate_alternate_contact",
        "PAUSED_STOPPED":"stop_outreach",
    }
    action=actions.get(stage,"hold_for_review")
    objective="advance_verified_customer_conversation"
    if stage=="FIRST_TOUCH":
        # Named business owners, sales leads and technical contacts can have
        # a useful direct discussion; referral is an optional next step.
        if role=="sales_gateway" and not person.get("name"):
            objective="confirm_procurement_owner"
            action="ask_referral"
        elif role=="procurement":
            objective="explore_relevant_supply"
            action="ask_supplier_evaluation"
        elif person.get("name"):
            action="introduce_relevant_supply"
            objective="explore_direct_commercial_conversation"
        else:
            objective="confirm_recipient_role"
            action="confirm_contact_role"
    elif stage.startswith("NO_REPLY_"):
        objective="followup_without_repeating_intro"
        if role=="sales_gateway" and stage=="NO_REPLY_D7":
            action="brief_referral_reminder"
        # D15 and D30 must not resend the same referral request endlessly;
        # the next stage still needs its own business goal and prior evidence.
    elif stage=="FOLLOWUP_PENDING":
        objective="respect_existing_cadence"
    elif stage=="QUIET_REVIEW_D90":
        objective="internal_reassess_no_auto_outreach"
    elif stage=="REPLIED_CLARIFY":
        objective="answer_last_verified_customer_message"
    elif stage=="RFQ_QUOTE":
        objective="respond_using_validated_quote_and_order_requirements"
        if not (snapshot.get("commercial") or {}).get("quotes_verified_for_customer_copy"):
            action="confirm_missing_terms"
    elif stage=="SAMPLE_TRIAL":
        objective="confirm_actual_sample_or_test_status"
        samples=(snapshot.get("commercial") or {}).get("samples") or []
        if samples and not any(x.get("shipped_at") or x.get("delivered_at") for x in samples):
            action="verify_sample_status"
    elif stage=="NEGOTIATION":
        objective="resolve_one_documented_issue"
    elif stage=="PAUSED_STOPPED":
        objective="no_external_contact"
    primary_cta={
        "ask_referral":"Could you connect us with raw-material purchasing?",
        "ask_supplier_evaluation":"Would you consider evaluating an additional supplier?",
        "confirm_contact_role":"Could you direct this to the responsible buyer?",
        "brief_referral_reminder":"May I follow up on the procurement contact?",
        "brief_reminder":"May I check whether this is relevant to your team?",
        "focused_application_followup":"Would product specifications help your evaluation?",
        "low_pressure_final_followup":"Would a later follow-up be more useful?",
        "respond_to_buyer":"What is the most important remaining requirement?",
        "answer_rfq_with_verified_terms":"Which specification should we confirm?",
        "confirm_missing_terms":"Which specification should we verify before quoting?",
        "verify_sample_status":"Could you confirm the sample stage?",
        "confirm_sample_milestone":"Do you have an update on the trial?",
        "resolve_confirmed_commercial_blocker":"Which item should we clarify next?",
    }.get(action)
    history=snapshot.get("timeline") or {}
    prev=(history.get("sent_email_refs") or [])
    parent=prev[0] if prev else None
    contact_email=str(person.get("email") or "").casefold()
    if stage.startswith("NO_REPLY_") and parent and contact_email and (
        str(parent.get("recipient") or "").casefold()==contact_email):
        thread_policy="reply_to_verified_outbound_parent"
    elif stage.startswith("NO_REPLY_"):
        thread_policy="new_thread_on_recipient_change"
        reason.append("followup_recipient_thread_mismatch")
        # An old same-recipient outgoing alone cannot prove a new contact may
        # be contacted; the existing routing policy remains authoritative.
    elif stage=="REPLIED_CLARIFY" and channel=="email":
        thread_policy="preserve_verified_inbound_parent"
    else:
        thread_policy="new_thread_or_channel_context"
    if stage in ("FOLLOWUP_PENDING","QUIET_REVIEW_D90"):
        blockers.append("no_external_draft_due")
    # Preserve existing approved/queued drafts; the planner never duplicates
    # a draft solely because the opportunity text is different.
    active=(snapshot.get("timeline") or {}).get("active_mail_drafts") or []
    active_wa=(snapshot.get("timeline") or {}).get("active_whatsapp_drafts") or []
    if stage=="FOLLOWUP_PENDING" and (active or active_wa):
        objective="protect_existing_queued_draft"
        action=("preserve_approved_draft" if any(
            x.get("status") in ("scheduled","sending") for x in active+active_wa)
            else "dedupe_check")
    if snapshot.get("provider_receipt_state")=="unsettled":
        action="hold_for_provider_receipt"
        objective="wait_for_unsettled_provider_receipt"
        blockers.append("provider_receipt_unsettled")
        reason.append("provider_call_result_ambiguous")
    decision={
        "schema_version":VERSION,"stage":stage,"channel":channel,
        "primary_objective":objective,"recipient_role":role,
        "action":action,"one_primary_cta":primary_cta,
        "allowed_product_codes":codes,
        "product_claim_level":"tentative_supplier_option",
        "thread_policy":thread_policy,
        "cadence_authority":state["cadence_authority"],
        "due_at_bj":state["due_at_bj"],
        "source_task_id":state["source_task_id"],
        "snapshot_hash":snapshot["snapshot_hash"],
        "send_permission":"none",
        "human_approval_required":True,
        "reason_codes":list(dict.fromkeys(reason)),
        "blockers":list(dict.fromkeys(blockers)),
    }
    return decision
