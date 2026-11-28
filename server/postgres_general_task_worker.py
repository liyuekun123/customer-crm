"""Private general task step: dispatch supported local lanes in queue order."""
import json
from postgres_task_queue import PrivateTaskQueue
from postgres_internal_review_worker import PrivateInternalReviewWorker
from postgres_low_frequency_worker import PrivateLowFrequencyWorker
from postgres_pause_worker import PrivatePauseWorker
from task_claim_repository import PrivateTaskClaims,TaskClaimConflict


class PrivateGeneralTaskWorker:
    def __init__(self,queue,claims):
        if not isinstance(queue,PrivateTaskQueue) or not isinstance(claims,PrivateTaskClaims):
            raise ValueError("Private queue and claim repositories required")
        self.queue=queue
        self.claims=claims
        self.handlers={
            "would_internal_review":PrivateInternalReviewWorker(claims,queue.reader),
            "would_roll_low_frequency_review":PrivateLowFrequencyWorker(claims,queue.reader),
            "would_pause_if_no_change":PrivatePauseWorker(claims,queue.reader),
        }

    def run(self,limit,*,run_id,holding):
        if type(limit) is not int or not 1<=limit<=20 or not run_id or not callable(holding):
            raise ValueError("Invalid local task batch")
        # Durable admission, separate from business transactions. A crash
        # leaves the batch unresolved; a duplicate never executes more work.
        with self.claims.pool.transaction() as c:
            c.execute("SELECT pg_advisory_xact_lock(76431003)")
            prior=c.execute("SELECT requested_limit,status,result_json FROM local_task_batches WHERE run_id=%s",(run_id,)).fetchone()
            if prior:
                if prior[0]!=limit:raise TaskClaimConflict("Batch request changed")
                if prior[1]!="completed":raise TaskClaimConflict("Unresolved local batch")
                return {**json.loads(prior[2]),"replayed":True}
            if c.execute("SELECT 1 FROM local_task_batches WHERE status='running'").fetchone():
                raise TaskClaimConflict("Previous local batch requires reconciliation")
            c.execute("INSERT INTO local_task_batches(run_id,requested_limit,status) VALUES(%s,%s,'running')",
                (run_id,limit))
        snapshot=self.queue.snapshot()
        results=[]
        skipped=[]
        drained=False
        unresolved=False
        for item in snapshot["items"]:
            if item["queue"]!="auto_due":continue
            if holding():
                drained=True
                break
            if len(results)>=limit:break
            tid=item["id"]
            if item.get("task_type") not in {"internal_review","low_frequency_review","pause_if_no_reply"}:
                skipped.append({"id":tid,"reason":"handler_not_adapted"})
                continue
            try:context=self.queue.reader.evaluate(tid)
            except (KeyError,NotImplementedError):
                skipped.append({"id":tid,"reason":"context_unavailable"})
                continue
            lane=context["plan"]["action"]
            handler=self.handlers.get(lane)
            if handler is None:
                skipped.append({"id":tid,"reason":"handler_not_adapted"})
                continue
            result=handler.run_one([(tid,item["updated_at"])],worker="private-general-task",
                run=run_id,request_id=f"{run_id}:local:{tid}")
            if result["executed"]:
                results.append(result)
            elif result.get("task_id"):
                # Claimed but evidence changed. Stop this batch and retain
                # the unresolved claim for reconciliation; do not retry.
                results.append(result)
                unresolved=True
                break
            else:
                skipped.append({"id":tid,"reason":result["reason"]})
        result={"ok":True,"scope":"supported_local_handlers_only","run_id":run_id,
            "executed_count":sum(bool(x["executed"]) for x in results),"items":results,
            "skipped_count":len(skipped),"skipped":skipped,"queue_truncated":snapshot["truncated"],
            "release_drained":drained,"replayed":False,"approved":False,"scheduled":False,"sent":False}
        if unresolved:
            result["reconciliation"]={"ok":False,"error":"local_task_claim_requires_reconciliation"}
        with self.claims.pool.transaction() as c:
            if c.execute("""UPDATE local_task_batches SET status='completed',result_json=%s
                    WHERE run_id=%s AND status='running'""",
                    (json.dumps(result,ensure_ascii=False),run_id)).rowcount!=1:
                raise TaskClaimConflict("Batch checkpoint changed")
        return result
