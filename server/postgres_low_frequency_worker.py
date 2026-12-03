"""Isolated structured low-frequency review; no outbound operations."""
from postgres_internal_review_worker import PrivateInternalReviewWorker
from task_claim_repository import TaskClaimConflict
import task_work_service as TWS


class PrivateLowFrequencyWorker(PrivateInternalReviewWorker):
    def eligible(self,c,context,classification,facts,plan,now):
        task=context["task"]
        due=TWS._dt(task.get("due_date"))
        policy=TWS._structured_policy(task)
        if not (task.get("task_type")=="low_frequency_review"
                and classification.get("structured_rule_valid") is True
                and policy is not None and not policy.get("requires_approval",True)
                and task.get("requires_approval")==0
                and task.get("kind")=="waiting" and task.get("is_send")==0
                and task.get("status")=="open" and not task.get("opportunity_id")
                and task.get("worker_state") in (None,"pending","auto_ready")
                and not TWS._is_cadence_task(task) and not TWS._linkedin_action_requested(task)
                and due is not None and now-TWS.datetime.timedelta(days=TWS.STALE_DAYS)<=due<=now
                and plan["action"]=="would_roll_low_frequency_review"
                and not plan["requires_human"] and not plan["requires_provider"]
                and not any(facts.get(k) for k in ("should_pause","new_source_evidence_exists","unresolved_research_contact_exists"))
                and not (context.get("customer") or {}).get("merged_into")
                and not context.get("active_email_outbox") and not context.get("active_whatsapp_outbox")):
            return False
        active=c.execute("SELECT 1 FROM sales_opportunities WHERE customer_id=%s AND closed_at IS NULL LIMIT 1",
                         (task["customer_id"],)).fetchone()
        return TWS.low_frequency_block_reason(context,facts,active) is None

    def apply(self,c,tid,token,*,worker,run,request_id,context):
        days=TWS._low_frequency_days(context["task"])
        result=c.execute("SELECT roll_private_low_frequency(%s,%s,%s,%s,%s)",
            (token,worker,run,request_id+":roll",days)).fetchone()[0]
        if result is None:raise TaskClaimConflict("Low-frequency transition rejected")
        return {"executed":True,"action":"moved_to_low_frequency","task_id":tid,
                "next_task_id":result["id"],"next_due_date":result["due"],"interval_days":days,
                "customer_status_unchanged":True,"created_outbox":False}
