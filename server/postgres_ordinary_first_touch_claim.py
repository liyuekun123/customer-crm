"""Original V3 existing-task claim, independent of recovery jobs.

Only the explicit linked Prospect email lane with current procurement-first
selection is supported. No opportunity, gate recovery, WA or legacy fallback.
A committed token is NOT permission to invoke a real Provider.
"""
import os
import secrets
import agent_work_service as AWS
import prospect_first_touch_v3 as FT
import prospect_procurement_first_v3 as PROC
import approval_budget_service as BUDGET
from postgres_recovery_draft_preflight import RecoveryClaimPort
from postgres_recovery_draft_claim import customer_claimed,occupied_claims
from postgres_commercial_context import ContextPort,prepare_copy_writer
from postgres_writer_source_versions import SourceBundle
from postgres_writer_consistency import acquire
from postgres_worker_preflight import missing_prerequisites
from provider_audit_repository import ProviderAuditRepository
import provider_efficiency_guard as EFF


def normalize_limits(limits):
    if limits is None:return {}
    if not isinstance(limits,dict) or any(k not in {"reserve_total","reserve_email","reserve_whatsapp","total","email","whatsapp"} or type(v) is not int or v<0 for k,v in limits.items()):
        raise ValueError("Invalid acquisition approval limits")
    if any(k.startswith("reserve_") for k in limits) and "reserve_total" not in limits:
        raise ValueError("Acquisition reserve_total required")
    return dict(limits)


def check_capacity(conn,approval,cid,owner,limits,*,own_claim=False):
    """Count all competing claims under the original approval lock or RR."""
    if not approval.configured():raise RuntimeError("first_touch_capacity_config_required")
    budget=BUDGET.check(conn,"email",customer_id=cid,owner_user_id=owner,repository=approval)
    if not budget["allowed"]:raise RuntimeError("approval_cap_reached")
    occupied=occupied_claims(conn,approval.config()["modes"]["email"],owner)-int(own_claim)
    if occupied<0:raise RuntimeError("first_touch_capacity_claim_missing")
    if occupied>=budget["remaining"]["email"]:raise RuntimeError("first_touch_generation_capacity_claimed")
    adjusted={**budget,"counts":{**budget["counts"],"email":budget["counts"]["email"]+occupied,
        "total":budget["counts"]["total"]+occupied}}
    if not AWS._approval_reserve_from_snapshot(adjusted,"email",limits)["allowed"]:
        raise RuntimeError("approval_capacity_reserved")


def claim_isolated(pool,task_id,*,owner,knowledge,approval_limits=None):
    if os.environ.get("CRM_TEST_MODE")!="1":raise PermissionError("Isolated ordinary task claim only")
    if not PROC.enabled():raise RuntimeError("procurement_first_required")
    limits=normalize_limits(approval_limits)
    bundle=SourceBundle(knowledge)
    token=secrets.token_hex(32)
    from postgres_qev_gate import RecoveryClaimEvidence
    with pool.transaction(read_only=True) as c:
        RecoveryClaimEvidence(c)
        if missing_prerequisites(c,"ordinary_first_touch_claim"):
            raise PermissionError("Missing ordinary first-touch claim privileges")
    with bundle.pin(),bundle.verify_current(),pool.transaction() as c:
        port=RecoveryClaimPort(c)
        c.execute("SET LOCAL lock_timeout='500ms'")
        approval=port.approval_store()
        approval.lock()
        port.qev_repo.admission_lock()
        acquire(c)
        task=port._read("SELECT id,customer_id,note,opportunity_id,updated_at FROM tasks WHERE id=%s",task_id).fetchone()
        if not task:raise RuntimeError("task_not_found")
        cid=task["customer_id"]
        customer=port.first_touch_customer(cid)
        if not customer or customer["owner_user_id"]!=owner:raise PermissionError("Ordinary task owner mismatch")
        if customer_claimed(c,cid):raise RuntimeError("first_touch_generation_claim_exists")
        note=str(task["note"] or "")
        sources=AWS._EXISTING_INITIAL_SOURCE_RE.findall(note)
        channels=AWS._EXISTING_INITIAL_CHANNEL_RE.findall(note)
        if len(sources)!=1 or task["opportunity_id"] or AWS._EXISTING_OPPORTUNITY_SOURCE_RE.search(note):
            raise RuntimeError("unsupported_first_touch_source")
        if len(channels)!=1 or channels[0].lower() not in ("email","auto"):
            raise RuntimeError("unsupported_first_touch_channel")
        linked=PROC.linked(c,cid,repository=port.procurement)
        if not linked or linked["id"]!=sources[0]:raise RuntimeError("prospect_customer_link_mismatch")
        state=FT.state(c,cid,task_id=task_id,repository=port)
        if not state["eligible"] or state["state"]!="task_ready":raise RuntimeError(state["state"])
        selected=PROC.assessment(c,cid,repository=port.procurement,evidence=port.identity)
        contact=selected.get("selected_contact_id")
        if not selected["scoped"] or not selected["ready"] or not contact:raise RuntimeError("procurement_research_wait")
        if not AWS._safe_send_time(dict(customer),"email").get("send_at_beijing"):raise RuntimeError("no_timezone")
        check_capacity(c,approval,cid,owner,limits)
        # Freeze the original task timestamp, source and actual recipient.
        # Do not synthesize a recovery job or choose a different contact.
        as_of=task["updated_at"] or AWS.now_str()
        result=prepare_copy_writer(c,ContextPort(c,base=port),cid,owner=owner,contact=contact,
            as_of=as_of,knowledge=knowledge,parallel_recipient=False)
        digest=result[4]
        if not EFF.can_attempt(c,cid,digest,task_name="generate_initial_outreach_v1:central_copy_gate",
            repository=ProviderAuditRepository(c,dialect="postgresql")):
            raise RuntimeError("provider_copy_rejected_cached")
        snapshot={"task_id":task_id,"customer_id":cid,"owner_user_id":owner,
            "contact_id":contact,"candidate_id":linked["id"],"requested_channel":channels[0].lower(),
            "task_note":note,"task_updated_at":task["updated_at"],"as_of":as_of,
            "context_hash":result[0].context_hash,"copy_context_digest":digest,
            "source_revision":bundle.revision,"approval_limits":limits}
        if FT.claim_transition(c,cid,task_id,repository=port,token=token,snapshot=snapshot)!=1:
            raise RuntimeError("first_touch_claim_changed")
        bundle.check()
    return {**snapshot,"claim_token":token,"claim_committed":True,"ai_authorized":False,
            "created":False,"sent":False}
