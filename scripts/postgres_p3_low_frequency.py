"""Private low-frequency transaction; relies on the trusted review executor."""
from postgres_p3_approval_schema import require_private_admin
from postgres_p3_permissions import definer
from task_work_service import LOW_FREQUENCY_ACTION,LOW_FREQUENCY_POLICY
import task_rule_policy as TRP

BODY="""DECLARE entry task_claim_requests%ROWTYPE; task tasks%ROWTYPE;
 prior task_claim_operations%ROWTYPE; successor tasks%ROWTYPE;
 stamp text; due text; next_id text; fp text; result jsonb; seq_no bigint;
BEGIN
 IF session_user<>'p3_task_claim' THEN RAISE EXCEPTION 'task role required' USING ERRCODE='42501'; END IF;
 IF days_arg IS NULL OR days_arg NOT BETWEEN 7 AND 365 OR request_arg IS NULL OR btrim(request_arg)='' THEN
   RAISE EXCEPTION 'invalid review interval or request' USING ERRCODE='22023';
 END IF;
 fp=encode(sha256(convert_to(jsonb_build_array(token_arg,worker_arg,run_arg,'low_frequency',days_arg)::text,'UTF8')),'hex');
 PERFORM pg_advisory_xact_lock(76431002);
 SELECT * INTO prior FROM task_claim_operations WHERE operation_id=request_arg;
 IF FOUND THEN
   IF prior.fingerprint<>fp THEN RAISE EXCEPTION 'operation request changed' USING ERRCODE='23514'; END IF;
   RETURN prior.outcome::jsonb;
 END IF;
 SELECT * INTO entry FROM task_claim_requests WHERE token=token_arg AND worker=worker_arg AND run_id=run_arg FOR UPDATE;
 IF NOT FOUND OR entry.state<>'claimed' THEN RETURN NULL; END IF;
 SELECT * INTO task FROM tasks WHERE id=entry.task_id FOR UPDATE;
 stamp=to_char(clock_timestamp() AT TIME ZONE 'Asia/Shanghai','YYYY-MM-DD HH24:MI:SS');
 IF NOT FOUND OR task.status<>'open' OR task.processing_state<>'claimed' OR task.claimed_by IS DISTINCT FROM worker_arg
   OR task.last_run_id IS DISTINCT FROM run_arg OR NULLIF(task.lease_until,'') IS NULL OR task.lease_until<=stamp
   OR task.task_type IS DISTINCT FROM 'low_frequency_review' OR task.kind<>'waiting' OR task.is_send<>0
   OR task.requires_approval IS DISTINCT FROM 0 OR task.rule_version IS DISTINCT FROM 'task-rule-v1'
   OR task.opportunity_id IS NOT NULL OR task.sent_event_id IS NOT NULL
   OR (task.worker_state IS NOT NULL AND task.worker_state NOT IN ('pending','auto_ready'))
   OR EXISTS(SELECT 1 FROM task_gates WHERE task_id=task.id AND status='open')
   OR EXISTS(SELECT 1 FROM email_outbox WHERE task_id=task.id)
   OR EXISTS(SELECT 1 FROM whatsapp_outbox WHERE task_id=task.id)
 THEN RETURN NULL; END IF;
 -- Existing structured successor must be a unique open internal review.
 -- Ambiguous or mismatched legacy successors require reconciliation.
 IF (SELECT count(*) FROM tasks WHERE source_task_id=task.id)>1 THEN RETURN NULL; END IF;
 SELECT * INTO successor FROM tasks WHERE source_task_id=task.id;
 IF FOUND THEN
   IF successor.customer_id<>task.customer_id OR successor.status<>'open' OR successor.kind<>'waiting'
     OR successor.task_type IS DISTINCT FROM 'low_frequency_review' OR successor.is_send<>0
     OR successor.requires_approval IS DISTINCT FROM 0 OR successor.due_date IS NULL
     OR successor.due_date<=stamp THEN RETURN NULL; END IF;
   next_id=successor.id; due=successor.due_date;
 ELSE
   due=to_char((clock_timestamp() AT TIME ZONE 'Asia/Shanghai')+make_interval(days=>days_arg),'YYYY-MM-DD HH24:MI');
   IF EXISTS(SELECT 1 FROM tasks WHERE customer_id=task.customer_id AND opportunity_id IS NULL
       AND action=ACTION_LITERAL AND due_date=due) THEN RETURN NULL; END IF;
   -- The private executor has already acquired the coarse evidence fence.
   -- Numeric max plus that fence is rehearsal-only, not a production allocator.
   SELECT COALESCE(max(substring(id from 5)::bigint),0)+1 INTO seq_no FROM tasks WHERE id ~ '^TSK-[0-9]{1,15}$';
   next_id='TSK-'||lpad(seq_no::text,greatest(4,length(seq_no::text)),'0');
   INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send,
       task_type,rule_version,trigger_type,trigger_at,attempt_index,requires_approval,auto_policy,policy_json,
       source_task_id,source_event_id,worker_state,next_worker_at)
   VALUES(next_id,task.customer_id,ACTION_LITERAL,due,'waiting','C',
       '【Agent低频维护】'||chr(10)||'来源待办：'||task.id||chr(10)||'复核周期：'||days_arg||' 天'||chr(10)||
       '仅内部复核，不自动联系客户；任何后续 Email/WhatsApp 仍需重新走审批。',
       'open',stamp,stamp,0,'low_frequency_review','task-rule-v1','due_at',due,0,0,'low_frequency',POLICY_LITERAL,
       task.id,task.event_id,'pending',due);
 END IF;
 UPDATE tasks SET status='done',done_at=stamp,processing_state='done',claimed_by=NULL,claimed_at=NULL,
   lease_until=NULL,last_worker_at=stamp,updated_at=stamp,next_worker_at=NULL WHERE id=task.id;
 UPDATE task_claim_requests SET state='released',release_state='done',retry_at=NULL WHERE token=token_arg;
 result=jsonb_build_object('id',next_id,'due',due);
 INSERT INTO task_claim_operations(operation_id,token,fingerprint,outcome,recorded_at)
 VALUES(request_arg,token_arg,fp,result::text,stamp);
 INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,reason,worker_run_id,evidence_json,changed_at)
 VALUES('tasks',task.id,'status','open','done','task_worker','General Task Worker：转低频维护，下一次内部复核 '||due,
     run_arg,jsonb_build_object('operation_id',request_arg,'next_task_id',next_id,'interval_days',days_arg)::text,stamp);
 RETURN result;
END"""

def install(c):
    from psycopg import sql
    require_private_admin(c)
    c.execute("SET LOCAL search_path TO p3_task_claim,pg_catalog")
    c.execute("GRANT SELECT(task_id,status) ON task_gates TO p3_task_lifecycle_guard")
    c.execute("""GRANT INSERT(id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send,
      task_type,rule_version,trigger_type,trigger_at,attempt_index,requires_approval,auto_policy,policy_json,
      source_task_id,source_event_id,worker_state,next_worker_at) ON tasks TO p3_task_lifecycle_guard""")
    policy=TRP.normalize_task_rule(task_type="low_frequency_review",policy=LOW_FREQUENCY_POLICY,
        requires_approval=False)["policy_json"]
    body=BODY.replace("ACTION_LITERAL",sql.Literal(LOW_FREQUENCY_ACTION).as_string(c)).replace("POLICY_LITERAL",sql.Literal(policy).as_string(c))
    definer(c,"p3_task_claim","roll_private_low_frequency",
        "token_arg text,worker_arg text,run_arg text,request_arg text,days_arg integer","jsonb",body,
        "p3_task_lifecycle_guard",("p3_task_claim",))
