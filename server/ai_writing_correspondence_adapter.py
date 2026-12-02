"""S6 follow-up/reply compatibility bridge to one Layer1/2/3 engine.

CRM's existing quote coverage, D7/30-day cadence, local send hours,
recipient rotation, inbound classification, quote authority, owner approval,
RFC parent and SMTP remain entirely outside this adapter.
"""
from __future__ import annotations
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo
import ai_writing_rollout as FLAGS
import ai_commercial_context_service as CONTEXT
import ai_sales_draft_service as SALES
import ai_draft_integrity_service as REVIEW
import ai_followup_commercial_quality as COMMERCIAL_QUALITY


class _ExplicitNoDraftDecision(Exception):
    """Internal routing result, not a Provider exception or rejected copy."""


def _is_explicit_no_draft_followup(result):
    if not isinstance(result,dict):return False
    if str(result.get('followup_decision') or '') not in ('research_first','defer'):
        return False
    if not str(result.get('decision_reason') or '').strip():
        return False
    return not any(str(result.get(k) or '').strip() for k in
                   ('suggested_body','suggested_reply','reply_body','draft_body'))

def _reply_copy(result):
    """Read the canonical Provider schema, retaining old adapter aliases."""
    subject=result.get("suggested_reply_subject") or result.get("reply_subject")
    body=result.get("suggested_reply_body") or result.get("reply_body") or result.get("suggested_reply")
    return str(subject or "").strip(),str(body or "").strip()

def generate(conn,customer_id,contact_id,legacy_context,*,lane,
             legacy_provider,analysis=False,trace=None,thread_subject=None):
    if lane not in {"followup","reply"}:raise ValueError("invalid lane")
    trace=trace if trace is not None else {}
    if lane=="followup" and conn is not None and contact_id:
        import sales_recipient_policy as SALES_ROUTE
        record=conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=?",(contact_id,customer_id)).fetchone()
        if record and SALES_ROUTE.sales_address(conn,customer_id,record["email"],dict(record)):
            SALES_ROUTE.log_pre_provider(conn,lane=lane,customer_id=customer_id,contact_id=contact_id)
            raise SALES.WriterError(SALES_ROUTE.REASON)
    # BEFORE any legacy, shadow or V3 AI-writing Provider path. Sender
    # identity, RFC continuity and recipient selection have already happened
    # in the caller; QEV can only validate that selected exact address.
    import quickemailverification_service as QEV
    if QEV.required():
        record=(conn.execute(
            "SELECT email FROM contacts WHERE id=? AND customer_id=?",
            (contact_id,customer_id)).fetchone() if contact_id else None)
        if not record:
            raise SALES.WriterError("qev_contact_missing_or_not_linked")
        result=QEV.gate(conn,record["email"],customer_id=customer_id,
                        contact_id=contact_id,lane=lane)
        if not result["allowed"]:
            trace["qev_pre_provider_block"]=result["reason"]
            raise SALES.WriterError(result["reason"])
    owner=None
    if conn is not None:
        try:
            row=conn.execute("SELECT owner_user_id FROM customers WHERE id=?",
                             (customer_id,)).fetchone()
            owner=str(row[0] or "").strip() if row else None
        except Exception:pass
    mode=FLAGS.mode(lane,owner_user_id=owner,customer_id=customer_id)
    trace["three_layer_mode"]=mode
    if mode=="legacy":
        if conn is not None and conn.in_transaction:
            conn.commit()
        return legacy_provider(legacy_context)
    if not owner:
        if mode in {"v3","canary"}:
            raise SALES.WriterError("v3_customer_owner_missing")
        if conn is not None and conn.in_transaction:
            conn.commit()
        return legacy_provider(legacy_context)
    try:
        c=CONTEXT.build(conn,customer_id,contact_id=contact_id,
            owner_user_id=owner,stage=("reply" if analysis else "followup"),
            channel="email",as_of=datetime.now(
                ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds"))
    except Exception as exc:
        trace["three_layer_context_note"]=type(exc).__name__
        if mode in {"v3","canary"}:
            # A missing/unsafe factual projection must not silently bypass S3
            # on the formal V3 lane. The original draft remains untouched.
            raise SALES.WriterError(
                "v3_context_unavailable:"+type(exc).__name__) from exc
        if conn is not None and conn.in_transaction:
            conn.commit()
        return legacy_provider(legacy_context)
    if thread_subject:
        c=replace(c,stage_requirements={
            **c.stage_requirements,"thread_subject":thread_subject},
            context_hash="")
    trace["three_layer_context_hash"]=c.context_hash
    if mode=="shadow":
        if conn is not None and conn.in_transaction:
            conn.commit()
        return legacy_provider(legacy_context)
    raw={}
    def provider(payload):
        import ai_writing_input_projection as INPUT
        enriched=INPUT.merge_legacy(payload,legacy_context,lane=lane)
        # Low-confidence telemetry is a *ranking hint*, never a verified
        # customer statement, product use, or license for aggressive follow-up.
        if conn is not None:
            import email_engagement_service as ENG
            signals=ENG.ai_context(conn,customer_id,actor=owner)
            if signals["open_signal_count"] or signals["link_interest"]:
                enriched["engagement"]=signals
                enriched["engagement_policy"]=(
                    "Technical pixel/link requests are weak, bot-prone signals; "
                    "never tell the customer we observed them, never assert "
                    "purchase or product use, and retain normal D7 cadence.")
        # Preserve real previously quoted grade focus separately; it is a
        # business commitment, not the complete seller SKU permission list.
        # Omit when legacy_context merely passed the full sellable catalogue.
        offered=legacy_context.get("allowed_products") or []
        if offered:
            catalogue_codes={
                str(item.get("code") or "").strip()
                for item in (payload.get("seller_catalogue") or [])
                if isinstance(item,dict) and item.get("code")
            }
            offered_codes={
                str(item.get("code") if isinstance(item,dict) else item or "").strip()
                for item in offered
            } - {""}
            if not (catalogue_codes and offered_codes >= catalogue_codes):
                enriched["historical_focused_products"]=offered
        trace["three_layer_model_input_bytes"]=INPUT.json_bytes(enriched)
        trace["three_layer_legacy_input_bytes"]=INPUT.json_bytes(
            {**legacy_context,**payload})
        if conn is not None and conn.in_transaction:
            conn.commit()
        out=legacy_provider(enriched)
        if not isinstance(out,dict):return out
        raw.update(out)
        if lane=='followup' and _is_explicit_no_draft_followup(out):
            # A valid provider decision to research/defer intentionally has
            # NO customer email body. Let the existing CRM stage controller
            # persist 'research_first' instead of raising a WriterError and
            # charging 30m -> 2h -> 24h retries for the same decision.
            raise _ExplicitNoDraftDecision()
        if analysis:
            from reply_next_action_policy import decision
            if decision(out):
                raise _ExplicitNoDraftDecision()
            # Reply analysis also returns intent, requirements, risks and
            # blocking_questions. Writer uses a reversible projection only.
            subject,body=_reply_copy(out)
            if not body:
                return {
                    **out,"suggested_subject":str(subject or
                        thread_subject or "Re: Customer inquiry"),
                    "suggested_body":"No reply draft: awaiting business clarification.",
                }
            return {**out,
                "suggested_subject":str(subject or
                    thread_subject or "Re: Customer inquiry"),
                "suggested_body":body}
        return out
    try:
        draft=SALES.write(c,provider=provider)
    except _ExplicitNoDraftDecision:
        trace['three_layer_no_draft_decision']=str(raw.get('followup_decision') or raw.get('reply_decision'))
        return raw
    # When AI requires clarification, old analysis workflow owns the
    # needs_human check. Don't invent or approve a reply on its behalf.
    if analysis and (raw.get("blocking_questions") or not _reply_copy(raw)[1]):
        trace["three_layer_awaiting_human"]="provider_clarification"
        return raw
    integrity=REVIEW.review(c,draft)
    if integrity.hard_errors:
        raise SALES.WriterError("three-layer factual review: "+
                                ";".join(integrity.hard_errors))
    quality=COMMERCIAL_QUALITY.assess(c,draft)
    if quality["revision_needed"] and not analysis:
        # One bounded, auditable Provider retry only when a verified quotation
        # was reduced to generic copy. Never impose a fixed SKU count/template.
        original=dict(raw)
        prior_draft=draft
        raw.clear()
        try:
            revision={
                "reason":quality["notes"],
                "supporting_source_refs":quality["basis"],
                "objective":"Choose the buyer-specific commercial angle for the "
                            "existing quotation; use relevant, verified quote "
                            "and buyer feedback naturally, without repeating "
                            "expired prices or implying an old quote is valid.",
                "instruction":"Rewrite the whole proposed email for human "
                              "approval, not a mechanical date/grade insertion. "
                              "No mandatory SKU count or stock phrase."
            }
            candidate=SALES.write(c,provider=lambda payload:provider({
                **payload,"commercial_quality_revision":revision}))
            candidate_review=REVIEW.review(c,candidate)
            candidate_quality=COMMERCIAL_QUALITY.assess(c,candidate)
            if not candidate_review.hard_errors and not candidate_quality["revision_needed"]:
                draft=candidate
                integrity=candidate_review
                trace["three_layer_quality_rewrite"]="accepted"
                raw["_commercial_quality_audit"]={
                    "initial_source_receipt":(
                        (original.get("_provider_audit") or {}).get("result_receipt_id")),
                    "reason":quality["notes"],"result":"revised_once"}
            else:
                raw.clear()
                raw.update(original)
                trace["three_layer_quality_rewrite"]="kept_original_for_review"
        except Exception as exc:
            raw.clear()
            raw.update(original)
            trace["three_layer_quality_rewrite"]="retry_unavailable:"+type(exc).__name__
        if draft is prior_draft:
            integrity=REVIEW.review(c,draft)
    trace["three_layer_soft_notes"]=integrity.soft_advisories
    if analysis:
        # Preserve ALL analysis fields: intent, requested items, quote
        # blocking questions, risk flags and revision history.
        return {**raw,"reply_subject":draft.subject,
                "reply_body":draft.body,"suggested_reply_subject":draft.subject,
                "suggested_reply_body":draft.body}
    return {**raw,"suggested_subject":draft.subject,
            "suggested_body":draft.body,
            "focus_products":draft.selected_products}
