"""Read-only native PostgreSQL task facts and planning in a private rehearsal."""
from task_context_queries import TaskContextReader
from task_work_service import load_task_context,classify_task,evaluate_task_facts,plan_task_action

CONTEXT_TABLES=("tasks","customers","contacts","events","email_outbox","email_inbound",
    "whatsapp_outbox","whatsapp_inbound","email_bounces","email_reply_analysis",
    "whatsapp_reply_assist","sales_opportunities","prospect_candidates","prospect_evidence","change_log")


class PrivateTaskContext:
    def __init__(self,pool):
        from postgres_runtime_pool import RuntimePool,endpoint
        if not isinstance(pool,RuntimePool) or pool.role!="p3_task_context_reader":
            raise ValueError("Private task context reader pool required")
        endpoint(pool.root,pool.role,"rehearsal-marker")
        self.pool=pool

    def evaluate(self,task_id):
        with self.pool.transaction(read_only=True) as c:
            context=load_task_context(c,task_id,reader=TaskContextReader(c,dialect="postgresql"))
            classification=classify_task(context["task"])
            facts=evaluate_task_facts(context,classification)
            plan=plan_task_action(context,classification,facts)
            return {"context":context,"classification":classification,"facts":facts,"plan":plan}
