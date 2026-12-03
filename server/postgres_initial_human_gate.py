"""Original human-review task and P4 gate persistence on the isolated writer."""
from postgres_qev_gate import RecoverySwapEvidence
from postgres_display_ids import next_display_id
import services as AUDIT

TASK_FIELDS=("id,customer_id,event_id,opportunity_id,action,due_date,kind,priority,note,"
    "created_at,updated_at,is_send,task_type,rule_version,trigger_type,trigger_at,"
    "attempt_index,max_attempts,requires_approval,auto_policy,policy_json,source_task_id,"
    "source_event_id,worker_state,next_worker_at")
GATE_FIELDS=("id,task_id,customer_id,gate_type,gate_source,evidence_json,entered_at,last_checked_at,"
    "recovery_hint,attempt_count,max_attempts,schedule_version,next_check_at,last_recovery_at,"
    "last_result,exhausted_at,status,created_at,updated_at,resolved_at,resolution_reason")
GATE_INSERT=("id,task_id,customer_id,gate_type,gate_source,evidence_json,entered_at,last_checked_at,"
    "recovery_hint,attempt_count,max_attempts,schedule_version,next_check_at,created_at,updated_at")
GATE_UPDATE="gate_source,evidence_json,last_checked_at,recovery_hint,updated_at,status,resolved_at,resolution_reason"

class InitialHumanGatePort:
    """Caller holds final writer fact fence and owns commit/rollback."""
    def __init__(self,conn):
        RecoverySwapEvidence(conn)
        if conn.execute("SHOW transaction_read_only").fetchone()[0]!="off":
            raise PermissionError("Human gate requires write transaction")
        self.conn=conn

    def existing(self,cid,marker):
        return self.conn.execute("""SELECT id FROM tasks WHERE customer_id=%s AND status='open' AND note ILIKE %s ORDER BY id COLLATE "C" LIMIT 1""",(cid,"%"+marker+"%")).fetchone()

    def exact_task(self,cid,action,due):
        return self.conn.execute("SELECT id FROM tasks WHERE customer_id=%s AND action=%s AND COALESCE(due_date,'')=COALESCE(%s,'') AND opportunity_id IS NULL",(cid,action,due)).fetchone()

    def reset(self,tid,action,now):
        self.conn.execute("UPDATE tasks SET action=%s,processing_state='idle',updated_at=%s WHERE id=%s AND status='open'",(action,now,tid))

    def next(self):return next_display_id(self.conn,"tasks")

    def insert_task(self,fields):
        if len(fields)!=25 or fields[11]!=0 or fields[12]!="human_review" or fields[18]!=1:
            raise ValueError("Only non-sendable human review tasks allowed")
        self.conn.execute("INSERT INTO tasks("+TASK_FIELDS+",status) VALUES ("+",".join(["%s"]*25)+",'open')",fields)

    def gate_task(self,tid):
        return self.conn.execute("SELECT id,customer_id,status FROM tasks WHERE id=%s",(tid,)).fetchone()

    def open_gate(self,tid):
        return self.conn.execute('SELECT '+GATE_FIELDS+' FROM task_gates WHERE task_id=%s AND status=\'open\' ORDER BY entered_at DESC,id COLLATE "C" DESC LIMIT 1',(tid,)).fetchone()

    def gate_row(self,gid):
        return self.conn.execute("SELECT "+GATE_FIELDS+" FROM task_gates WHERE id=%s",(gid,)).fetchone()

    def refresh_gate(self,gid,source,evidence,now,hint):
        self.conn.execute("UPDATE task_gates SET gate_source=%s,evidence_json=%s,last_checked_at=%s,recovery_hint=%s,updated_at=%s WHERE id=%s AND status='open'",(source,evidence,now,hint,now,gid))

    def supersede_gate(self,gid,now,typ):
        self.conn.execute("UPDATE task_gates SET status='superseded',resolved_at=%s,resolution_reason=%s,updated_at=%s WHERE id=%s AND status='open'",(now,"superseded_by:"+typ,now,gid))

    def insert_gate(self,fields):
        self.conn.execute("INSERT INTO task_gates("+GATE_INSERT+",status) VALUES ("+",".join(["%s"]*15)+",'open')",fields)

    def audit_gate(self,gid,old,new,reason,actor):
        from postgres_recipient_purpose_worker import AUDIT_COLUMNS
        def write(record):
            self.conn.execute("INSERT INTO change_log ("+",".join(AUDIT_COLUMNS)+") VALUES ("+",".join(["%s"]*len(AUDIT_COLUMNS))+")",tuple(record[k] for k in AUDIT_COLUMNS))
        AUDIT.log_change(self.conn,"task_gates",gid,"status",old,new,reason=reason,actor=actor,write_row=write)
