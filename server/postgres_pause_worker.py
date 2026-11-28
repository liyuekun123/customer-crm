"""Private structured pause lane; no outbound operations."""
from postgres_internal_review_worker import PrivateInternalReviewWorker
from task_claim_repository import TaskClaimConflict
import task_work_service as TWS


class PrivatePauseWorker(PrivateInternalReviewWorker):
    def eligible(self,c,context,classification,facts,plan,now):
        task=context["task"]
        policy=TWS._structured_policy(task)
        due=TWS._dt(task.get("due_date"))
        if not (task.get("task_type") in {"pause_if_no_reply","internal_review"}
                and classification.get("structured_rule_valid") is True
                and policy is not None and not policy.get("requires_approval",True)
                and task.get("requires_approval")==0
                and task.get("kind")=="action" and task.get("is_send")==0
                and task.get("status")=="open" and not task.get("opportunity_id")
                and task.get("worker_state") in (None,"auto_ready")
                and not TWS._is_cadence_task(task) and not TWS._linkedin_action_requested(task)
                and due is not None and now-TWS.datetime.timedelta(days=TWS.STALE_DAYS)<=due<=now
                and plan["action"]=="would_pause_if_no_change"
                and not plan["requires_human"] and not plan["requires_provider"]
                and not any(facts.get(k) for k in ("should_pause","new_source_evidence_exists","unresolved_research_contact_exists"))
                and not (context.get("customer") or {}).get("merged_into")
                and not context.get("active_email_outbox") and not context.get("active_whatsapp_outbox")
                and TWS.pause_block_reason(context,facts) is None):
            return False
        # Conservative private-lane restriction: other open work or an
        # existing active opportunity requires a separate business decision.
        cid=task["customer_id"]
        return not c.execute("""SELECT EXISTS(SELECT 1 FROM sales_opportunities WHERE customer_id=%s AND closed_at IS NULL)
            OR EXISTS(SELECT 1 FROM tasks WHERE customer_id=%s AND id<>%s AND status='open')""",
            (cid,cid,task["id"])).fetchone()[0]

    def apply(self,c,tid,token,*,worker,run,request_id,context):
        result=c.execute("SELECT pause_private_customer(%s,%s,%s,%s)",
            (token,worker,run,request_id+":pause")).fetchone()[0]
        if result is None:raise TaskClaimConflict("Customer pause rejected")
        return {"executed":True,"action":"paused_customer_and_closed_task","task_id":tid,
                "customer_status_before":result["before"],"customer_status_after":"暂停","created_outbox":False}
