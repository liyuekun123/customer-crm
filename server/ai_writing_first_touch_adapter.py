"""S4 first-touch compatibility bridge; CRM adapter only.

Return the same Provider result shape as the old worker. The original
worker owns its existing source/contact, duplicate, approval and outbox
checks. Shadow is PURE context projection with ZERO additional Provider
calls or business writes.
"""
from __future__ import annotations
import ai_writing_rollout as FLAGS
import ai_commercial_context_service as CONTEXT
import ai_sales_draft_service as SALES
import ai_draft_integrity_service as REVIEW

def generate(conn,customer,contact,legacy_context,*,legacy_provider,
             trace=None,actor=None):
    trace=trace if trace is not None else {}
    import sales_recipient_policy as SALES_ROUTE
    if SALES_ROUTE.sales_address(conn,customer.get("id"),(contact or {}).get("email"),contact):
        SALES_ROUTE.log_pre_provider(conn,lane="first_touch",customer_id=customer.get("id"),contact_id=(contact or {}).get("id"))
        raise SALES.WriterError(SALES_ROUTE.REASON)
    owner=str(actor or customer.get("owner_user_id") or "").strip()
    mode=FLAGS.mode("first_touch",owner_user_id=owner,
                    customer_id=customer.get("id"))
    trace["three_layer_mode"]=mode
    if mode=="legacy" or conn is None or not owner:
        if conn is not None and conn.in_transaction:
            conn.commit()
        return legacy_provider(legacy_context)
    try:
        ctx=CONTEXT.build(conn,customer["id"],owner_user_id=owner,
            contact_id=(contact or {}).get("id"),
            stage="first_touch",channel="email",
            as_of=str(legacy_context.get("as_of") or
                      legacy_context.get("execution_at") or
                      __import__("datetime").datetime.now(
                          __import__("zoneinfo").ZoneInfo(
                              "Asia/Shanghai")).isoformat(timespec="seconds")))
    except Exception as e:
        trace["three_layer_context_note"]=type(e).__name__
        # Some pre-CRM prospects have no customer row yet. That path has
        # no authoritative CRM evidence adapter; preserve its legacy
        # eligibility/approval behavior, don't manufacture a context.
        trace["three_layer_fallback"]="unresolved_customer_context"
        if conn is not None and conn.in_transaction:
            conn.commit()
        return legacy_provider(legacy_context)
    trace["three_layer_context_hash"]=ctx.context_hash
    if mode=="shadow":
        # No extra model call, no external source discovery, no outbox writes.
        if conn is not None and conn.in_transaction:
            conn.commit()
        return legacy_provider(legacy_context)
    def engagement():
        if conn is not None:
            import email_engagement_service as ENG
            return ENG.ai_context(conn,customer["id"],actor=owner)
        return None
    return generate_prepared(ctx,legacy_context,legacy_provider=legacy_provider,
                             engagement=engagement,trace=trace,
                             before_provider=(lambda: conn.commit() if getattr(conn,"in_transaction",False) else None) if conn is not None else None)


def generate_prepared(ctx,legacy_context,*,legacy_provider,engagement,trace=None,before_provider=None):
    """Original active-mode adapter over an already verified context.

    The caller owns recipient admission, feature mode, evidence preparation
    and Provider receipt/audit. This function does not open a database or
    start a transaction. A PG caller can release its read snapshot before
    invoking the Provider. No fallback to legacy or a template occurs here.
    """
    trace=trace if trace is not None else {}
    trace["three_layer_context_hash"]=ctx.context_hash
    raw_result={}
    def provider(new_payload):
        # Keep the old transport/skill settings temporarily; adopt source
        # authority and full seller catalogue from Layer 1.
        import ai_writing_input_projection as INPUT
        portable=INPUT.merge_legacy(new_payload,legacy_context,
                                    lane="first_touch")
        signals=engagement()
        if signals is not None:
            if signals["open_signal_count"] or signals["link_interest"]:
                portable["engagement"]=signals
                portable["engagement_policy"]=(
                    "Technical requests are not customer purchase facts. "
                    "Use at most as a weak selection hint without mentioning tracking.")
        trace["three_layer_model_input_bytes"]=INPUT.json_bytes(portable)
        trace["three_layer_legacy_input_bytes"]=INPUT.json_bytes(
            {**legacy_context,**new_payload})
        if before_provider is not None:
            before_provider()
        generated=legacy_provider(portable)
        if isinstance(generated,dict):raw_result.update(generated)
        return generated
    try:
        draft=SALES.write(ctx,provider=provider)
    except SALES.WriterError as exc:
        from ai_mail_validation_log import safe
        meta=raw_result.get("_provider_audit") or {}
        trace["three_layer_writer_failure"]=safe(exc)
        trace["three_layer_result_receipt"]=meta.get("result_receipt_id")
        trace["three_layer_result_received"]=bool(raw_result)
        trace["three_layer_result_has_body"]=bool(str(raw_result.get("suggested_body") or "").strip())
        trace["three_layer_result_has_subject"]=bool(str(raw_result.get("suggested_subject") or "").strip())
        trace["provider_hard_risks"]=[safe(x,200) for x in (raw_result.get("risk_flags") or [])[:5]]
        raise
    verdict=REVIEW.review(ctx,draft)
    trace["three_layer_hard_errors"]=list(verdict.hard_errors)
    trace["three_layer_soft_notes"]=list(verdict.soft_advisories)
    if verdict.hard_errors:
        from ai_mail_validation_log import safe
        trace["three_layer_writer_failure"]="factual_review_rejected"
        trace["three_layer_result_received"]=bool(raw_result)
        trace["three_layer_result_receipt"]=(raw_result.get("_provider_audit") or {}).get("result_receipt_id")
        trace["provider_hard_risks"]=[safe(x,200) for x in verdict.hard_errors[:5]]
        raise SALES.WriterError("3-layer factual review rejected draft: "+
                                ";".join(verdict.hard_errors))
    return {
        "suggested_subject":draft.subject,
        "suggested_body":draft.body,
        "focus_products":draft.selected_products,
        "risk_flags":list(raw_result.get("risk_flags") or []),
        "research":raw_result.get("research") or {},
        "draft_strategy":raw_result.get("draft_strategy"),
        # IOAI's original validation consumes these Provider fields. Do not
        # silently turn a valid confidence into zero after Layer 3 review.
        "confidence":raw_result.get("confidence"),
        "summary":raw_result.get("summary"),
        "personalization_basis":raw_result.get("personalization_basis") or [],
        "suggested_message":raw_result.get("suggested_message") or "",

        "_provider_audit":raw_result.get("_provider_audit"),
        "writing_decision":draft.writing_decision,
        "three_layer_context_hash":ctx.context_hash,
        "three_layer_contract_version":ctx.schema_version,
    }
