"""S5 owner AI rewrite bridge; old EML locking/transaction stays untouched."""
from __future__ import annotations
from dataclasses import replace
import ai_writing_rollout as FLAGS
import ai_commercial_context_service as CONTEXT
import ai_sales_draft_service as SALES
import ai_draft_integrity_service as REVIEW
import ai_followup_commercial_quality as COMMERCIAL_QUALITY

def generate(conn,original,customer,contact,actor,legacy_context,
             *,parent,legacy_provider,trace=None):
    trace=trace if trace is not None else {}
    import sales_recipient_policy as SALES_ROUTE
    if SALES_ROUTE.errors(conn,original):
        SALES_ROUTE.log_pre_provider(conn,lane="ai_rewrite",customer_id=customer.get("id"),
                                    email_id=original.get("id"),contact_id=(contact or {}).get("id"))
        raise SALES.WriterError(SALES_ROUTE.REASON)
    mode=FLAGS.mode("ai_rewrite",owner_user_id=actor,
                   customer_id=customer.get("id"))
    trace["three_layer_mode"]=mode
    if mode=="legacy":
        if conn is not None and conn.in_transaction:
            conn.commit()
        return legacy_provider(legacy_context)
    # Rewriting is only invoked AFTER _safe_old, hash, actor, thread and
    # contact checks. Owner does not gain automatic approval/send rights.
    stage="followup" if parent or legacy_context.get(
        "recipient_previous_sent_mail") else "first_touch"
    try:
        ctx=CONTEXT.build(conn,customer["id"],
            contact_id=(contact or {}).get("id"),owner_user_id=actor,
            stage=stage,channel="email",
            as_of=str(legacy_context.get("as_of") or
                __import__("datetime").datetime.now(
                    __import__("zoneinfo").ZoneInfo(
                        "Asia/Shanghai")).isoformat(timespec="seconds")))
    except Exception as e:
        if mode=="shadow":
            trace["three_layer_context_note"]=type(e).__name__
            if conn is not None and conn.in_transaction:
                conn.commit()
            return legacy_provider(legacy_context)
        raise
    # The recipient may be an owner's manually-entered generic inbox.
    # Lack of matching contact is not a reason to silently use another one.
    expected=str(original.get("to_addr") or "").strip().lower()
    actual=str(ctx.recipient.get("email") or "").strip().lower()
    if actual and expected and actual!=expected:
        raise ValueError("selected contact differs from original recipient")
    if stage!="first_touch" and parent:
        ctx=replace(ctx,stage_requirements={
            **ctx.stage_requirements,"thread_subject":str(original.get("subject") or "")},
            context_hash="")
    trace["three_layer_context_hash"]=ctx.context_hash
    if mode=="shadow":
        if conn is not None and conn.in_transaction:
            conn.commit()
        return legacy_provider(legacy_context)
    raw={}
    def portable_provider(payload):
        import ai_writing_input_projection as INPUT
        merged=INPUT.merge_legacy(payload,legacy_context,lane="ai_rewrite")
        if conn is not None:
            import email_engagement_service as ENG
            signals=ENG.ai_context(conn,customer["id"],actor=actor)
            if signals["open_signal_count"] or signals["link_interest"]:
                merged["engagement"]=signals
                merged["engagement_policy"]=(
                    "Observed pixel/link requests are weak technical clues, "
                    "never evidence of customer purchase, use, or approval. "
                    "Do not mention tracking to the recipient.")
        trace["three_layer_model_input_bytes"]=INPUT.json_bytes(merged)
        trace["three_layer_legacy_input_bytes"]=INPUT.json_bytes(
            {**legacy_context,**payload})
        if conn is not None and conn.in_transaction:
            conn.commit()
        result=legacy_provider(merged)
        if isinstance(result,dict):raw.update(result)
        return result
    owner_guidance=(legacy_context.get("review_rewrite") or {}).get(
        "user_guidance") or ""
    draft=SALES.write(ctx,provider=portable_provider,guidance=owner_guidance)
    quality=COMMERCIAL_QUALITY.assess(ctx,draft)
    if quality["revision_needed"]:
        # A source-backed quote follow-up should not be rewritten to another
        # interchangeable reminder. Retry once, preserving the old draft
        # until the normal rewrite transaction validates a replacement.
        original=dict(raw)
        old_draft=draft
        raw.clear()
        try:
            note={"reason":quality["notes"],"supporting_source_refs":quality["basis"],
                  "objective":"Rewrite for the buyer's actual quotation and "
                              "commercial feedback, without claiming old "
                              "prices remain valid or requiring a SKU count."}
            candidate=SALES.write(
                ctx,provider=lambda payload:portable_provider({
                    **payload,"commercial_quality_revision":note}),
                guidance=owner_guidance)
            candidate_review=REVIEW.review(ctx,candidate)
            if (not candidate_review.hard_errors
                    and not COMMERCIAL_QUALITY.assess(
                        ctx,candidate)["revision_needed"]):
                draft=candidate
                trace["three_layer_quality_rewrite"]="accepted"
                trace["first_quality_source_receipt"]=(
                    (original.get("_provider_audit") or {}).get("result_receipt_id"))
            else:
                raw.clear()
                raw.update(original)
                trace["three_layer_quality_rewrite"]="kept_original_for_review"
        except Exception as exc:
            raw.clear()
            raw.update(original)
            trace["three_layer_quality_rewrite"]="retry_unavailable:"+type(exc).__name__
    review=REVIEW.review(ctx,draft)
    trace["three_layer_soft_notes"]=review.soft_advisories
    if review.hard_errors:
        raise SALES.WriterError("factual review failed: "+";".join(review.hard_errors))
    return {
        "suggested_subject":draft.subject,"suggested_body":draft.body,
        "focus_products":draft.selected_products,
        "risk_flags":list(raw.get("risk_flags") or []),
        "research":raw.get("research") or {},
        "draft_strategy":raw.get("draft_strategy"),
        "_provider_audit":raw.get("_provider_audit"),
        "writing_decision":draft.writing_decision,
        "three_layer_context_hash":ctx.context_hash,
    }
