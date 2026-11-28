"""Private customer pause transaction; trusted local-only review executor."""
from postgres_p3_approval_schema import require_private_admin
from postgres_p3_permissions import definer

BODY="""DECLARE entry task_claim_requests%ROWTYPE; task tasks%ROWTYPE;
 prior task_claim_operations%ROWTYPE; customer customers%ROWTYPE;
 stamp text; fp text; result jsonb;
BEGIN
 IF session_user<>'p3_task_claim' THEN RAISE EXCEPTION 'task role required' USING ERRCODE='42501'; END IF;
 IF request_arg IS NULL OR btrim(request_arg)='' THEN RAISE EXCEPTION 'invalid pause request' USING ERRCODE='22023'; END IF;
 fp=encode(sha256(convert_to(jsonb_build_array(token_arg,worker_arg,run_arg,'pause_customer')::text,'UTF8')),'hex');
 PERFORM pg_advisory_xact_lock(76431002);
 SELECT * INTO prior FROM task_claim_operations WHERE operation_id=request_arg;
 IF FOUND THEN
   IF prior.fingerprint<>fp THEN RAISE EXCEPTION 'operation request changed' USING ERRCODE='23514'; END IF;
   RETURN prior.outcome::jsonb;
 END IF;
 PERFORM lock_internal_review_evidence();
 SELECT * INTO entry FROM task_claim_requests WHERE token=token_arg AND worker=worker_arg AND run_id=run_arg FOR UPDATE;
 IF NOT FOUND OR entry.state<>'claimed' THEN RETURN NULL; END IF;
 SELECT * INTO task FROM tasks WHERE id=entry.task_id FOR UPDATE;
 stamp=to_char(clock_timestamp() AT TIME ZONE 'Asia/Shanghai','YYYY-MM-DD HH24:MI:SS');
 IF NOT FOUND OR task.status<>'open' OR task.processing_state<>'claimed' OR task.claimed_by IS DISTINCT FROM worker_arg
   OR task.last_run_id IS DISTINCT FROM run_arg OR NULLIF(task.lease_until,'') IS NULL OR task.lease_until<=stamp
   OR task.task_type IS NULL OR task.task_type NOT IN ('internal_review','pause_if_no_reply')
   OR task.kind<>'action' OR task.is_send<>0 OR task.requires_approval IS DISTINCT FROM 0
   OR task.rule_version IS DISTINCT FROM 'task-rule-v1' OR task.opportunity_id IS NOT NULL OR task.sent_event_id IS NOT NULL
   OR (task.worker_state IS NOT NULL AND task.worker_state<>'auto_ready')
   OR task.action IS NULL OR task.action !~ '暂停|安静收尾|不再主动(触达|联系)'
   OR (task.task_type='internal_review' AND COALESCE(task.policy_json::jsonb->>'on_no_reply',task.auto_policy,'')<>'pause_customer')
   OR EXISTS(SELECT 1 FROM task_gates WHERE task_id=task.id AND status='open')
   OR EXISTS(SELECT 1 FROM tasks WHERE customer_id=task.customer_id AND id<>task.id AND status='open')
   OR EXISTS(SELECT 1 FROM sales_opportunities WHERE customer_id=task.customer_id AND closed_at IS NULL)
   OR EXISTS(SELECT 1 FROM email_outbox WHERE customer_id=task.customer_id AND (task_id=task.id OR status NOT IN ('sent','cancelled','sent_archive_failed')))
   OR EXISTS(SELECT 1 FROM whatsapp_outbox WHERE customer_id=task.customer_id AND (task_id=task.id OR status NOT IN ('sent','cancelled')))
 THEN RETURN NULL; END IF;
 SELECT * INTO customer FROM customers WHERE id=task.customer_id FOR UPDATE;
 IF NOT FOUND OR customer.status IS NULL OR customer.status NOT IN ('已发邮件','已发WhatsApp','已双渠道发送')
   OR COALESCE(customer.excluded,0)<>0 OR customer.merged_into IS NOT NULL THEN RETURN NULL; END IF;
 UPDATE customers SET status='暂停',updated_at=stamp WHERE id=customer.id;
 UPDATE tasks SET status='done',done_at=stamp,processing_state='done',claimed_by=NULL,claimed_at=NULL,
   lease_until=NULL,last_worker_at=stamp,updated_at=stamp,next_worker_at=NULL WHERE id=task.id;
 UPDATE task_claim_requests SET state='released',release_state='done',retry_at=NULL WHERE token=token_arg;
 result=jsonb_build_object('before',customer.status,'after','暂停');
 INSERT INTO task_claim_operations(operation_id,token,fingerprint,outcome,recorded_at)
 VALUES(request_arg,token_arg,fp,result::text,stamp);
 INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,reason,worker_run_id,evidence_json,changed_at)
 VALUES('tasks',task.id,'status','open','done','task_worker','General Task Worker：明确无新变化分支，客户自动暂停',
   run_arg,jsonb_build_object('operation_id',request_arg,'customer_id',customer.id)::text,stamp),
 ('customers',customer.id,'status',customer.status,'暂停','task_worker','General Task Worker：Task '||task.id||' 明确要求无新变化后暂停',
   run_arg,jsonb_build_object('operation_id',request_arg,'task_id',task.id)::text,stamp);
 RETURN result;
END"""

def install(c):
    require_private_admin(c)
    c.execute("SET LOCAL search_path TO p3_task_claim,pg_catalog")
    c.execute("GRANT SELECT ON customers TO p3_task_lifecycle_guard")
    c.execute("GRANT UPDATE(status,updated_at) ON customers TO p3_task_lifecycle_guard")
    # Existing customer_guard is invoker-rights in this private schema.
    # Allow only its approval evidence columns to be read by the NOLOGIN
    # lifecycle owner; keep all original triggers and decision writes intact.
    c.execute("GRANT SELECT(customer_id,decision,consumed_at,approved_at) ON lanjing_human_account_decisions TO p3_task_lifecycle_guard")
    c.execute("GRANT SELECT(customer_id,status) ON email_outbox,whatsapp_outbox TO p3_task_lifecycle_guard")
    c.execute("GRANT SELECT(customer_id,closed_at) ON sales_opportunities TO p3_task_lifecycle_guard")
    c.execute("GRANT SELECT(task_id,status) ON task_gates TO p3_task_lifecycle_guard")
    c.execute("GRANT EXECUTE ON FUNCTION lock_internal_review_evidence() TO p3_task_lifecycle_guard")
    definer(c,"p3_task_claim","pause_private_customer",
        "token_arg text,worker_arg text,run_arg text,request_arg text","jsonb",BODY,
        "p3_task_lifecycle_guard",("p3_task_claim",))
