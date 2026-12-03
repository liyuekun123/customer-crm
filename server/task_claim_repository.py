"""Task claim persistence. PG is isolated, with conservative unknown recovery."""
from database_access import Statement

CLAIM=Statement(
    """UPDATE tasks SET claimed_by=:worker,claimed_at=:stamp,lease_until=:lease,last_run_id=:run,
    processing_state='claimed',last_worker_at=:stamp,updated_at=:stamp
    WHERE id=:id AND status='open'
    AND processing_state NOT IN ('awaiting_approval','loop_frozen','provider_paused','prospect_draft_running')
    AND (:human=1 OR processing_state<>'needs_human')
    AND (processing_state<>'deferred' OR (NULLIF(next_worker_at,'') IS NOT NULL AND next_worker_at<=:stamp))
    AND (lease_until IS NULL OR lease_until='' OR lease_until<=:stamp OR claimed_by=:worker)""",
    """UPDATE tasks SET claimed_by=%(worker)s,claimed_at=%(stamp)s,lease_until=%(lease)s,last_run_id=%(run)s,
    processing_state='claimed',last_worker_at=%(stamp)s,updated_at=%(stamp)s
    WHERE id=%(id)s AND status='open'
    AND processing_state IN ('idle','deferred')
    AND (processing_state<>'deferred' OR (NULLIF(next_worker_at,'') IS NOT NULL AND next_worker_at<=%(stamp)s))
    AND NULLIF(claimed_by,'') IS NULL AND NULLIF(lease_until,'') IS NULL AND %(human)s=0""",
    ("worker","stamp","lease","run","id","human"))
RELEASE=Statement(
    """UPDATE tasks SET claimed_by=NULL,claimed_at=NULL,lease_until=NULL,last_run_id=:run,
    processing_state=:state,last_worker_at=:stamp,updated_at=:stamp
    WHERE id=:id AND claimed_by=:worker""",
    """UPDATE tasks SET claimed_by=NULL,claimed_at=NULL,lease_until=NULL,last_run_id=%(run)s,
    processing_state=%(state)s,last_worker_at=%(stamp)s,updated_at=%(stamp)s
    WHERE id=%(id)s AND claimed_by=%(worker)s AND last_run_id=%(run)s
    AND processing_state='claimed' AND status='open'""",
    ("run","state","stamp","id","worker"))


class TaskClaimConflict(RuntimeError):
    pass


class PrivateTaskClaims:
    """Trusted internal ledger; no business execution or automatic recovery."""
    def __init__(self,pool):
        from postgres_runtime_pool import RuntimePool,endpoint
        if not isinstance(pool,RuntimePool) or pool.role!="p3_task_claim":
            raise ValueError("Private task claim pool required")
        endpoint(pool.root,pool.role,"rehearsal-marker")
        self.pool=pool

    @staticmethod
    def _clock(c,seconds=300):
        return tuple(c.execute("""SELECT
            to_char(statement_timestamp() AT TIME ZONE 'Asia/Shanghai','YYYY-MM-DD HH24:MI:SS'),
            to_char((statement_timestamp()+make_interval(secs=>%s)) AT TIME ZONE 'Asia/Shanghai','YYYY-MM-DD HH24:MI:SS')""",(seconds,)).fetchone())

    @staticmethod
    def _execute(c,statement,**kw):
        sql,args=statement.bind(kw,dialect="postgresql")
        return c.execute(sql,args)

    def claim(self,candidates,*,worker,run,request_id,lease_seconds=300):
        """Ordered (id, updated_at) pairs from an already evaluated queue.

        No independent classifier, provider calls, or outbound task execution.
        Replays of a request return its prior decision, never a second claim.
        """
        import hashlib,json,uuid
        pairs=tuple(candidates)
        if (not worker or not run or not request_id or type(lease_seconds) is not int
                or not 60<=lease_seconds<=3600 or len(pairs)>1000
                or len({p[0] for p in pairs})!=len(pairs)):
            raise ValueError("Invalid task claim request")
        fingerprint=hashlib.sha256(json.dumps([worker,run,pairs,lease_seconds],ensure_ascii=False).encode()).hexdigest()
        with self.pool.transaction() as c:
            c.execute("SELECT pg_advisory_xact_lock(76431002)")
            prior=c.execute("SELECT fingerprint,task_id,token,state FROM task_claim_requests WHERE request_id=%s",(request_id,)).fetchone()
            if prior:
                if prior[0]!=fingerprint:raise TaskClaimConflict("Claim request changed")
                return {"task_id":prior[1],"token":prior[2],"state":prior[3],"replayed":True}
            stamp,lease=self._clock(c,lease_seconds)
            result={"task_id":None,"token":None,"state":"empty","replayed":False}
            for eid,version in pairs:
                row=c.execute("""SELECT t.id FROM tasks t JOIN customers cu ON cu.id=t.customer_id
                    WHERE t.id=%s AND t.updated_at IS NOT DISTINCT FROM %s
                    AND t.status='open' AND (t.kind='action' OR
                        (t.kind='waiting' AND t.task_type='low_frequency_review' AND t.requires_approval=0)) AND t.is_send=0
                    AND t.processing_state IN ('idle','deferred')
                    AND (t.worker_state IS NULL OR t.worker_state='auto_ready' OR
                        (t.task_type='low_frequency_review' AND t.kind='waiting' AND t.worker_state='pending'))
                    AND NULLIF(t.claimed_by,'') IS NULL AND NULLIF(t.lease_until,'') IS NULL
                    AND (NULLIF(t.next_worker_at,'') IS NULL OR t.next_worker_at<=%s)
                    AND (NULLIF(t.due_date,'') IS NULL OR t.due_date<=%s)
                    AND COALESCE(t.task_type,'') NOT IN ('lanjing_pool_research','prospect_post_promotion_v3',
                      'lanjing_development_activate','lanjing_development_followup')
                    AND COALESCE(cu.excluded,0)=0 AND cu.merged_into IS NULL
                    AND lower(COALESCE(cu.status,'')) NOT LIKE '%%暂停%%'
                    AND lower(COALESCE(cu.status,'')) NOT LIKE '%%停止联系%%'
                    AND lower(COALESCE(cu.status,'')) NOT LIKE '%%do_not_contact%%'
                    AND lower(COALESCE(cu.status,'')) NOT LIKE '%%stopped%%'
                    FOR UPDATE OF t SKIP LOCKED""",(eid,version,stamp,stamp)).fetchone()
                if not row:continue
                if self._execute(c,CLAIM,worker=worker,stamp=stamp,lease=lease,run=run,id=eid,human=0).rowcount!=1:
                    continue
                result.update(task_id=eid,token=str(uuid.uuid4()),state="claimed")
                break
            c.execute("""INSERT INTO task_claim_requests(request_id,fingerprint,task_id,token,worker,run_id,state,created_at)
                 VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",(request_id,fingerprint,result["task_id"],result["token"],worker,run,result["state"],stamp))
            return result

    def release(self,token,*,worker,run,state="idle",next_worker_at=None):
        """Release only a known completed internal attempt, not unknown effects."""
        import datetime
        if state not in ("idle","deferred","needs_human"):
            raise ValueError("Unsupported release state")
        if state=="deferred":
            if not next_worker_at:raise ValueError("Deferred release needs a retry time")
            parsed=datetime.datetime.fromisoformat(next_worker_at)
            if parsed.tzinfo is not None:raise ValueError("Retry time must use Beijing local time")
            next_worker_at=parsed.strftime("%Y-%m-%d %H:%M:%S")
        elif next_worker_at is not None:raise ValueError("Retry time only valid for deferred release")
        with self.pool.transaction() as c:
            entry=c.execute("""SELECT task_id,state,release_state,retry_at FROM task_claim_requests
                WHERE token=%s AND worker=%s AND run_id=%s FOR UPDATE""",(token,worker,run)).fetchone()
            if not entry:raise TaskClaimConflict("Claim ownership changed")
            if entry[1]=="released":
                if tuple(entry)[2:]!=(state,next_worker_at):raise TaskClaimConflict("Release decision changed")
                return False
            stamp,_=self._clock(c)
            if state=="deferred" and next_worker_at<=stamp:raise ValueError("Retry time must be future")
            active=c.execute("""SELECT 1 FROM tasks WHERE id=%s AND claimed_by=%s AND last_run_id=%s
                AND processing_state='claimed' AND status='open' AND lease_until>%s FOR UPDATE""",
                (entry[0],worker,run,stamp)).fetchone()
            if not active:raise TaskClaimConflict("Lease expired or task changed; reconcile first")
            if self._execute(c,RELEASE,run=run,state=state,stamp=stamp,id=entry[0],worker=worker).rowcount!=1:
                raise TaskClaimConflict("Task state changed")
            c.execute("UPDATE tasks SET next_worker_at=%s WHERE id=%s",(next_worker_at,entry[0]))
            c.execute("""UPDATE task_claim_requests SET state='released',release_state=%s,retry_at=%s
                WHERE token=%s""",(state,next_worker_at,token))
            return True

    def _lifecycle(self,token,*,worker,run,request_id,operation,seconds=None,reason=None):
        from psycopg.errors import CheckViolation
        try:
            with self.pool.transaction() as c:
                result=c.execute("SELECT apply_task_lifecycle(%s,%s,%s,%s,%s,%s,%s)",
                    (token,worker,run,request_id,operation,seconds,reason)).fetchone()[0]
                if result is None:raise TaskClaimConflict("Task lease or state changed; reconcile first")
                return result
        except CheckViolation as exc:
            raise TaskClaimConflict("Lifecycle operation rejected") from exc

    def renew(self,token,*,worker,run,request_id,lease_seconds=300):
        if type(lease_seconds) is not int or not 60<=lease_seconds<=3600:
            raise ValueError("Invalid renewal duration")
        return self._lifecycle(token,worker=worker,run=run,request_id=request_id,
                               operation="renew",seconds=lease_seconds)

    def complete_internal_review(self,token,*,worker,run,request_id,reason):
        return self._lifecycle(token,worker=worker,run=run,request_id=request_id,
                               operation="complete",reason=reason)

    def quarantine_expired(self,token,*,worker,run,request_id,reason):
        """Explicit reconciliation hold; never marks unknown effects successful."""
        return self._lifecycle(token,worker=worker,run=run,request_id=request_id,
                               operation="quarantine",reason=reason)
