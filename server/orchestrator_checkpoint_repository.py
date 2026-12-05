"""Explicit dual-dialect checkpoint SQL. PostgreSQL remains rehearsal-only.

No step executes here. The caller commits each checkpoint before performing
external work and reconciles an uncertain outcome rather than replaying it.
"""
from database_access import Statement

CREATE_RUN=Statement(
    """INSERT INTO worker_orchestrator_runs(
       id,mode,status,requested_limit,requested_by,started_at,completed_steps,result_json,created_at,updated_at)
       VALUES(:id,'execute','running',:limit,:actor,:stamp,0,'{}',:stamp,:stamp)""",
    """INSERT INTO worker_orchestrator_runs(
       id,mode,status,requested_limit,requested_by,started_at,completed_steps,result_json,created_at,updated_at)
       VALUES(%(id)s,'execute','running',%(limit)s,%(actor)s,%(stamp)s,0,'{}',%(stamp)s,%(stamp)s)""",
    ("id","limit","actor","stamp"))
START=Statement(
    """INSERT INTO worker_orchestrator_steps(id,run_id,step_index,step_name,status,started_at,result_json,created_at,updated_at)
       VALUES(:id,:run,:idx,:name,'running',:stamp,'{}',:stamp,:stamp)""",
    """INSERT INTO worker_orchestrator_steps(id,run_id,step_index,step_name,status,started_at,result_json,created_at,updated_at)
       VALUES(%(id)s,%(run)s,%(idx)s,%(name)s,'running',%(stamp)s,'{}',%(stamp)s,%(stamp)s)""",
    ("id","run","idx","name","stamp"))
FINISH=Statement(
    """UPDATE worker_orchestrator_steps SET status=:status,finished_at=:finished,duration_ms=:duration,
       result_json=:result,error=:error,updated_at=:updated WHERE id=:id""",
    """UPDATE worker_orchestrator_steps SET status=%(status)s,finished_at=%(finished)s,duration_ms=%(duration)s,
       result_json=%(result)s,error=%(error)s,updated_at=%(updated)s WHERE id=%(id)s AND status='running'""",
    ("status","finished","duration","result","error","updated","id"))
SKIP=Statement(
    """INSERT OR IGNORE INTO worker_orchestrator_steps(id,run_id,step_index,step_name,status,finished_at,result_json,error,created_at,updated_at)
       VALUES(:id,:run,:idx,:name,'skipped',:stamp,'{}',:reason,:stamp,:stamp)""",
    """INSERT INTO worker_orchestrator_steps(id,run_id,step_index,step_name,status,finished_at,result_json,error,created_at,updated_at)
       VALUES(%(id)s,%(run)s,%(idx)s,%(name)s,'skipped',%(stamp)s,'{}',%(reason)s,%(stamp)s,%(stamp)s)
       ON CONFLICT DO NOTHING""",
    ("id","run","idx","name","stamp","reason"))


class CheckpointConflict(RuntimeError):
    pass


class PrivatePostgresCheckpoints:
    """Private pool, committed checkpoints, never executes actual workers."""
    def __init__(self,pool,step_order):
        from postgres_runtime_pool import RuntimePool,endpoint
        if not isinstance(pool,RuntimePool) or pool.role!="p3_worker_ledger":
            raise ValueError("Private worker ledger pool required")
        endpoint(pool.root,pool.role,"rehearsal-marker")
        self.pool=pool
        self.steps=tuple(step_order)
        if not self.steps or len(set(self.steps))!=len(self.steps):
            raise ValueError("Invalid step order")

    @staticmethod
    def _execute(c,statement,**kw):
        sql,args=statement.bind(kw,dialect="postgresql")
        return c.execute(sql,args)

    def create(self,*,limit,actor,stamp):
        if type(limit) is not int or not 1<=limit<=20 or not actor:
            raise ValueError("Invalid run parameters")
        with self.pool.transaction() as c:
            # Serialize allocation and admission across processes, not merely
            # within a single Python worker. The partial unique index is a
            # separate last-line guard. Never reclaim by age alone.
            c.execute("SELECT pg_advisory_xact_lock(76431001)")
            if c.execute("SELECT 1 FROM worker_orchestrator_runs WHERE status='running'").fetchone():
                raise CheckpointConflict("Existing run requires reconciliation")
            n=c.execute("SELECT COALESCE(max(substring(id from 5)::bigint),0)+1 FROM worker_orchestrator_runs WHERE id ~ '^ORC-[0-9]+$'").fetchone()[0]
            rid=f"ORC-{n:06d}"
            self._execute(c,CREATE_RUN,id=rid,limit=limit,actor=actor,stamp=stamp)
            return rid

    def _active(self,c,rid):
        row=c.execute("SELECT status FROM worker_orchestrator_runs WHERE id=%s FOR UPDATE",(rid,)).fetchone()
        if not row or row[0]!="running":raise CheckpointConflict("Run is no longer active")

    def start(self,rid,index,*,stamp):
        if type(index) is not int or not 1<=index<=len(self.steps):raise ValueError("Invalid step")
        sid=f"{rid}:{index:02d}"
        with self.pool.transaction() as c:
            self._active(c,rid)
            previous=c.execute("SELECT step_index,status,error FROM worker_orchestrator_steps WHERE run_id=%s ORDER BY step_index",(rid,)).fetchall()
            if len(previous)!=index-1 or any(r[0]!=i or not (r[1]=="completed" or
                    (r[1]=="failed" and str(r[2] or "").startswith("partial_failure:"))) for i,r in enumerate(previous,1)):
                raise CheckpointConflict("Missing or unresolved previous checkpoint")
            self._execute(c,START,id=sid,run=rid,idx=index,name=self.steps[index-1],stamp=stamp)
            return sid

    def finish(self,rid,index,*,status,duration,result,error,stamp):
        if status not in ("completed","failed") or type(duration) is not int or duration<0:
            raise ValueError("Invalid terminal checkpoint")
        if status=="failed" and str(error or "").startswith("partial_failure:"):
            from worker_orchestrator_service import partial_failures
            if result.get("ok") is not True or not partial_failures(result):
                raise CheckpointConflict("Partial failure requires explicit result evidence")
        from orchestrator_log_codec import encode_step, prepare_step_result_for_storage
        import json
        if type(index) is not int or not 1<=index<=len(self.steps):raise ValueError("Invalid step")
        step_name=self.steps[index-1]
        with self.pool.transaction() as c:
            self._active(c,rid)
            stored=prepare_step_result_for_storage(step_name,result,conn=c)
            raw=encode_step(step_name,json.dumps(stored,ensure_ascii=False,default=str))
            changed=self._execute(c,FINISH,id=f"{rid}:{index:02d}",status=status,finished=stamp,
                duration=duration,result=raw,error=error,updated=stamp)
            if changed.rowcount!=1:raise CheckpointConflict("Checkpoint already resolved or missing")
            c.execute("""UPDATE worker_orchestrator_runs SET completed_steps=(
                SELECT count(*) FROM worker_orchestrator_steps WHERE run_id=%s AND status='completed'),updated_at=%s WHERE id=%s""",
                (rid,stamp,rid))

    def close(self,rid,*,status,reason,stamp,drained=False,payload=None):
        if status not in ("completed","failed"):raise ValueError("Invalid terminal run status")
        with self.pool.transaction() as c:
            self._active(c,rid)
            rows=c.execute("SELECT step_index,status,error,step_name FROM worker_orchestrator_steps WHERE run_id=%s ORDER BY step_index",(rid,)).fetchall()
            if any(r[1]=="running" for r in rows):raise CheckpointConflict("Unresolved external step")
            if status=="completed" and (any(r[1]!="completed" for r in rows) or
                    (not drained and len(rows)!=len(self.steps))):
                raise CheckpointConflict("Incomplete run")
            if status=="failed" or drained:
                if status=="failed" and not reason:raise ValueError("Failure reason required")
                seen={r[0] for r in rows}
                for i,name in enumerate(self.steps,1):
                    if i not in seen:self._execute(c,SKIP,id=f"{rid}:{i:02d}",run=rid,idx=i,name=name,stamp=stamp,
                                                  reason="release_drain" if drained else reason)
            import json
            c.execute("""UPDATE worker_orchestrator_runs SET status=%s,finished_at=%s,error=%s,updated_at=%s,
                stopped_after=%s,result_json=%s WHERE id=%s""",
                (status,stamp,reason if status=="failed" else None,stamp,
                 rows[-1][3] if rows and (drained or (status=="failed" and len(rows)<len(self.steps))) else None,
                 json.dumps(payload or {},ensure_ascii=False,default=str),rid))
