"""Private task lifecycle schema, no production installer."""
from postgres_p3_permissions import definer
from postgres_p3_approval_schema import require_private_admin

DDL="""CREATE TABLE task_claim_operations(
 operation_id text PRIMARY KEY, token text NOT NULL REFERENCES task_claim_requests(token),
 fingerprint text NOT NULL, outcome text NOT NULL, recorded_at text NOT NULL)"""
BODY="""DECLARE entry task_claim_requests%ROWTYPE; task tasks%ROWTYPE;
 prior task_claim_operations%ROWTYPE; stamp text; expiry text; result text; fp text;
BEGIN
 IF session_user<>'p3_task_claim' THEN RAISE EXCEPTION 'task role required' USING ERRCODE='42501'; END IF;
 IF op_arg NOT IN ('renew','complete','quarantine') OR op_arg IS NULL OR token_arg IS NULL
 OR worker_arg IS NULL OR run_arg IS NULL OR request_arg IS NULL OR btrim(request_arg)=''
 OR (op_arg='renew' AND (seconds_arg IS NULL OR seconds_arg NOT BETWEEN 60 AND 3600))
 OR (op_arg<>'renew' AND (reason_arg IS NULL OR btrim(reason_arg)='' OR length(reason_arg)>1000))
 THEN RAISE EXCEPTION 'invalid lifecycle parameters' USING ERRCODE='22023'; END IF;
 fp=encode(sha256(convert_to(jsonb_build_array(token_arg,worker_arg,run_arg,op_arg,seconds_arg,reason_arg)::text,'UTF8')),'hex');
 PERFORM pg_advisory_xact_lock(76431002);
 SELECT * INTO prior FROM task_claim_operations WHERE operation_id=request_arg;
 IF FOUND THEN
   IF prior.fingerprint<>fp THEN RAISE EXCEPTION 'operation request changed' USING ERRCODE='23514'; END IF;
   RETURN prior.outcome;
 END IF;
 SELECT * INTO entry FROM task_claim_requests WHERE token=token_arg AND worker=worker_arg AND run_id=run_arg FOR UPDATE;
 IF NOT FOUND OR entry.state<>'claimed' THEN RETURN NULL; END IF;
 SELECT * INTO task FROM tasks WHERE id=entry.task_id FOR UPDATE;
 IF NOT FOUND OR task.status<>'open' OR task.processing_state<>'claimed'
 OR task.claimed_by IS DISTINCT FROM worker_arg OR task.last_run_id IS DISTINCT FROM run_arg
 OR NULLIF(task.lease_until,'') IS NULL THEN RETURN NULL; END IF;
 stamp=to_char(clock_timestamp() AT TIME ZONE 'Asia/Shanghai','YYYY-MM-DD HH24:MI:SS');
 IF op_arg='quarantine' THEN
   IF task.lease_until>stamp THEN RETURN NULL; END IF;
   UPDATE tasks SET processing_state='needs_human',claimed_by=NULL,claimed_at=NULL,lease_until=NULL,
     next_worker_at=NULL,last_worker_at=stamp,updated_at=stamp WHERE id=task.id;
   UPDATE task_claim_requests SET state='released',release_state='unknown_outcome',retry_at=NULL WHERE token=token_arg;
   result='needs_human';
 ELSE
   IF task.lease_until<=stamp THEN RETURN NULL; END IF;
   IF task.is_send<>0 OR task.kind<>'action' OR
      (task.worker_state IS NOT NULL AND task.worker_state<>'auto_ready') THEN RETURN NULL; END IF;
   IF op_arg='renew' THEN
     expiry=to_char((clock_timestamp()+make_interval(secs=>seconds_arg)) AT TIME ZONE 'Asia/Shanghai','YYYY-MM-DD HH24:MI:SS');
     result=greatest(task.lease_until,expiry);
     UPDATE tasks SET lease_until=result,last_worker_at=stamp,updated_at=stamp WHERE id=task.id;
   ELSE
     -- Only the internal-review lane is covered by this rehearsal.
     IF task.task_type IS DISTINCT FROM 'internal_review' OR task.sent_event_id IS NOT NULL
       OR EXISTS(SELECT 1 FROM email_outbox WHERE task_id=task.id)
       OR EXISTS(SELECT 1 FROM whatsapp_outbox WHERE task_id=task.id)
     THEN RETURN NULL; END IF;
     UPDATE tasks SET status='done',done_at=stamp,processing_state='done',
       claimed_by=NULL,claimed_at=NULL,lease_until=NULL,next_worker_at=NULL,last_worker_at=stamp,updated_at=stamp
       WHERE id=task.id;
     UPDATE task_claim_requests SET state='released',release_state='done',retry_at=NULL WHERE token=token_arg;
     result='done';
   END IF;
 END IF;
 INSERT INTO task_claim_operations(operation_id,token,fingerprint,outcome,recorded_at)
 VALUES(request_arg,token_arg,fp,result,stamp);
 INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,reason,worker_run_id,evidence_json,changed_at)
 VALUES('tasks',task.id,CASE op_arg WHEN 'renew' THEN 'lease_until' WHEN 'complete' THEN 'status' ELSE 'processing_state' END,
 CASE op_arg WHEN 'renew' THEN task.lease_until WHEN 'complete' THEN task.status ELSE task.processing_state END,
 result,'task_worker',CASE WHEN op_arg='renew' THEN 'lease renewed' ELSE reason_arg END,run_arg,
 jsonb_build_object('operation_id',request_arg,'operation',op_arg,'worker',worker_arg)::text,stamp);
 RETURN result;
END"""
ARGS="token_arg text,worker_arg text,run_arg text,request_arg text,op_arg text,seconds_arg integer,reason_arg text"
GRANTS=(
 "GRANT USAGE ON SCHEMA p3_task_claim TO p3_task_lifecycle_guard",
 "GRANT SELECT ON tasks,task_claim_requests TO p3_task_lifecycle_guard",
 "GRANT SELECT(task_id) ON email_outbox,whatsapp_outbox TO p3_task_lifecycle_guard",
 "GRANT UPDATE(status,done_at,processing_state,claimed_by,claimed_at,lease_until,next_worker_at,last_worker_at,updated_at) ON tasks TO p3_task_lifecycle_guard",
 "GRANT UPDATE(state,release_state,retry_at) ON task_claim_requests TO p3_task_lifecycle_guard",
 "GRANT SELECT,INSERT ON task_claim_operations TO p3_task_lifecycle_guard",
 "GRANT INSERT(entity,entity_id,field,old_value,new_value,actor,reason,worker_run_id,evidence_json,changed_at) ON change_log TO p3_task_lifecycle_guard",
)

def install(c):
    require_private_admin(c)
    c.execute("SET LOCAL search_path TO p3_task_claim,pg_catalog")
    c.execute("CREATE ROLE p3_task_lifecycle_guard NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS")
    c.execute(DDL)
    for statement in GRANTS:c.execute(statement)
    seq=c.execute("SELECT pg_get_serial_sequence('p3_task_claim.change_log','id')").fetchone()[0]
    if seq:c.execute("GRANT USAGE ON SEQUENCE "+seq+" TO p3_task_lifecycle_guard")
    definer(c,"p3_task_claim","apply_task_lifecycle",ARGS,"text",BODY,"p3_task_lifecycle_guard",("p3_task_claim",))
