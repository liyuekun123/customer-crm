"""Private, bounded native Worker: execute the original local-only review lane."""
from task_claim_repository import PrivateTaskClaims,TaskClaimConflict
from postgres_task_context import PrivateTaskContext
from task_context_queries import TaskContextReader
import task_work_service as TWS

REASON="General Task Worker：internal_review 已自动完成内部事实核验；未生成任何客户外发"


def review_eligible(context,classification,facts,plan,now):
    task=context["task"]
    policy=TWS._structured_policy(task)
    due=TWS._dt(task.get("due_date"))
    return bool(
        task.get("task_type")=="internal_review"
        and classification.get("structured_rule_valid") is True
        and classification["inferred_task_type"]=="internal_review"
        and policy is not None and not policy.get("requires_approval",True)
        and task.get("kind")=="action" and task.get("is_send")==0
        and task.get("status")=="open" and not task.get("opportunity_id")
        and task.get("worker_state") in (None,"auto_ready")
        and not TWS._is_cadence_task(task) and not TWS._linkedin_action_requested(task)
        and due is not None and now-TWS.datetime.timedelta(days=TWS.STALE_DAYS)<=due<=now
        and plan["action"]=="would_internal_review"
        and not plan["requires_human"] and not plan["requires_provider"]
        and facts["primary_branch"]=="ready_for_handler"
        and not any(facts.get(key) for key in (
            "new_contact_exists","new_source_evidence_exists","new_opportunity_exists",
            "new_user_input_exists","new_timeline_event_exists","new_draft_exists",
            "awaiting_approval","unresolved_research_contact_exists","should_pause"))
        and not any(TWS.internal_review_requirements(task))
        and not context.get("active_email_outbox") and not context.get("active_whatsapp_outbox"))


class PrivateInternalReviewWorker:
    def __init__(self,claims,reader):
        if not isinstance(claims,PrivateTaskClaims) or not isinstance(reader,PrivateTaskContext):
            raise ValueError("Private task repositories required")
        if claims.pool.root!=reader.pool.root:raise ValueError("Task repositories must share instance")
        self.claims=claims
        self.reader=reader

    @staticmethod
    def has_gate_or_link(c,tid):
        return bool(c.execute("""SELECT EXISTS(SELECT 1 FROM task_gates WHERE task_id=%s AND status='open')
            OR EXISTS(SELECT 1 FROM email_outbox WHERE task_id=%s)
            OR EXISTS(SELECT 1 FROM whatsapp_outbox WHERE task_id=%s)""",(tid,tid,tid)).fetchone()[0])

    def eligible(self,c,context,classification,facts,plan,now):
        return review_eligible(context,classification,facts,plan,now)

    def apply(self,c,tid,token,*,worker,run,request_id,context):
        outcome=c.execute("SELECT apply_task_lifecycle(%s,%s,%s,%s,'complete',NULL,%s)",
            (token,worker,run,request_id+":complete",REASON)).fetchone()[0]
        if outcome!="done":raise TaskClaimConflict("Review completion rejected")
        return {"executed":True,"action":"completed_internal_review","task_id":tid,"created_outbox":False}

    def run_one(self,candidates,*,worker,run,request_id):
        # Caller supplies ordered candidates already considered by the queue.
        # Do not claim unrelated lanes merely because a generic plan exists.
        eligible=[]
        for tid,version in candidates:
            with self.reader.pool.transaction(read_only=True) as c:
                if self.has_gate_or_link(c,tid):continue
                try:context=TWS.load_task_context(c,tid,reader=TaskContextReader(c,dialect="postgresql"))
                except (KeyError,NotImplementedError):continue
                classification=TWS.classify_task(context["task"])
                facts=TWS.evaluate_task_facts(context,classification)
                if context["task"].get("updated_at")!=version:continue
                plan=TWS.plan_task_action(context,classification,facts)
                if self.eligible(c,context,classification,facts,plan,TWS._now()):
                    eligible.append((tid,version))
        if not eligible:return {"executed":False,"reason":"no_supported_review"}
        claim=self.claims.claim(eligible,worker=worker,run=run,request_id=request_id)
        if claim["replayed"] or claim["state"]!="claimed":
            return {"executed":False,"reason":"claim_replayed_or_empty"}
        return self.finish_claim(claim["task_id"],claim["token"],worker=worker,run=run,request_id=request_id)

    def finish_claim(self,tid,token,*,worker,run,request_id):
        # Private coarse evidence fence for the local-only operation. No network
        # or callbacks inside the transaction, and no retry on unknown commit.
        with self.claims.pool.transaction() as c:
            c.execute("SELECT pg_advisory_xact_lock(76431002)")
            c.execute("SELECT lock_internal_review_evidence()")
            context=TWS.load_task_context(c,tid,reader=TaskContextReader(c,dialect="postgresql"))
            task=context["task"]
            if task.get("claimed_by")!=worker or task.get("last_run_id")!=run or task.get("processing_state")!="claimed":
                raise TaskClaimConflict("Review claim changed")
            if not c.execute("SELECT 1 FROM task_claim_requests WHERE token=%s AND task_id=%s AND worker=%s AND run_id=%s AND state='claimed'",
                    (token,tid,worker,run)).fetchone():
                raise TaskClaimConflict("Review token changed")
            classification=TWS.classify_task(task)
            facts=TWS.evaluate_task_facts(context,classification)
            plan=TWS.plan_task_action(context,classification,facts)
            if self.has_gate_or_link(c,tid) or not self.eligible(c,context,classification,facts,plan,TWS._now()):
                # Known non-execution: leave the durable claim for reconciliation.
                # No automatic completion, retry or synthetic business decision.
                return {"executed":False,"reason":"review_requires_other_workflow","task_id":tid}
            return self.apply(c,tid,token,worker=worker,run=run,request_id=request_id,context=context)
