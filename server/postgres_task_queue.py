"""Isolated native queue routing, not a production scheduler."""
from postgres_task_context import PrivateTaskContext
from task_queue_queries import OPEN_TASKS_POSTGRES,PENDING_APPROVAL_POSTGRES,CURRENT_GATE_POSTGRES
import task_work_service as TWS
import task_gate_service as TGS
from approval_repository import PostgresApprovalRepository
from postgres_bounce_readiness import resume_evidence


class UnadaptedQueueDependency(RuntimeError):
    pass


def _unadapted(*args):
    raise UnadaptedQueueDependency("Live bounce recovery evidence not adapted")


class PrivateTaskQueue:
    def __init__(self,reader):
        if not isinstance(reader,PrivateTaskContext):raise ValueError("Private context reader required")
        self.reader=reader

    def snapshot(self,*,now=None,limit=1000):
        if type(limit) is not int or not 1<=limit<=1000:raise ValueError("Invalid queue limit")
        current=TWS._now(now)
        buckets={name:[] for name in (*TWS.QUEUE_BUCKETS,"unadapted_dependency")}
        with self.reader.pool.transaction(read_only=True) as c:
            budget=PostgresApprovalRepository(c)
            for raw in c.execute(OPEN_TASKS_POSTGRES).fetchall():
                task=dict(raw)
                cls=TWS.classify_task(task)
                tid=task["id"]
                try:
                    bucket=TWS.queue_bucket_from_evidence(task,cls,current,
                        pending_approval=lambda:bool(c.execute(PENDING_APPROVAL_POSTGRES,(tid,tid)).fetchone()[0]),
                        current_gate=lambda:TGS._decode(c.execute(CURRENT_GATE_POSTGRES,(tid,)).fetchone()),
                        capacity_allowed=lambda channel:TWS.ABS.check(c,channel,customer_id=task["customer_id"],repository=budget)["allowed"],
                        bounce_ready=lambda:resume_evidence(c,task)["ready"])
                except UnadaptedQueueDependency:
                    bucket="unadapted_dependency"
                # An expired claim is not proof that a previous action was
                # never executed. Keep the legacy queue policy visible, but
                # do not advertise the private PG row as runnable.
                original_bucket=bucket
                if bucket in {"auto_due","stale"} and task.get("processing_state")=="claimed":
                    bucket="blocked"
                buckets[bucket].append({"id":tid,"updated_at":task.get("updated_at"),
                    "customer_id":task["customer_id"],"task_type":task.get("task_type"),
                    "due_date":task.get("due_date"),"priority":task.get("priority"),"queue":bucket,
                    "legacy_queue":original_bucket,
                    **cls})
        items=[item for group in buckets.values() for item in group]
        return {"counts":{k:len(v) for k,v in buckets.items()},"total_open":len(items),"items":items[:limit],
                "truncated":len(items)>limit,"scope":"queue_routing_only"}

    def run_local_review(self,executor,*,worker,run,request_id):
        from postgres_internal_review_worker import PrivateInternalReviewWorker
        if not isinstance(executor,PrivateInternalReviewWorker) or executor.reader is not self.reader:
            raise ValueError("Executor must share queue context reader")
        snap=self.snapshot()
        candidates=[(x["id"],x["updated_at"]) for x in snap["items"] if x["queue"]=="auto_due"
                    and x.get("task_type")=="internal_review"]
        return executor.run_one(candidates,worker=worker,run=run,request_id=request_id)

    def run_low_frequency(self,executor,*,worker,run,request_id):
        from postgres_low_frequency_worker import PrivateLowFrequencyWorker
        if not isinstance(executor,PrivateLowFrequencyWorker) or executor.reader is not self.reader:
            raise ValueError("Executor must share queue context reader")
        snap=self.snapshot()
        candidates=[(x["id"],x["updated_at"]) for x in snap["items"] if x["queue"]=="auto_due"
                    and x.get("task_type")=="low_frequency_review"]
        return executor.run_one(candidates,worker=worker,run=run,request_id=request_id)

    def run_pause(self,executor,*,worker,run,request_id):
        from postgres_pause_worker import PrivatePauseWorker
        if not isinstance(executor,PrivatePauseWorker) or executor.reader is not self.reader:
            raise ValueError("Executor must share queue context reader")
        snap=self.snapshot()
        candidates=[(x["id"],x["updated_at"]) for x in snap["items"] if x["queue"]=="auto_due"
                    and x.get("task_type") in {"pause_if_no_reply","internal_review"}]
        return executor.run_one(candidates,worker=worker,run=run,request_id=request_id)
