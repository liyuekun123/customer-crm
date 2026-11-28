"""Native PostgreSQL Worker checkpoint contract, synthetic private instance."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import secrets
import threading

from postgres_isolated_rehearsal import cluster,PG
from postgres_catalog_shape import verify_shape
from postgres_runtime_pool import RuntimePool
from orchestrator_checkpoint_repository import PrivatePostgresCheckpoints,CheckpointConflict
from orchestrator_log_codec import decode_step
from worker_orchestrator_service import STEP_ORDER
from worker_orchestrator_service import PAUSED_BACKGROUND_ALLOWED_STEPS
from postgres_orchestrator_executor import run_private_cycle
from orchestrator_priority_policy import prospect_priority

STAMP="2030-01-07 09:00:00"
ROLE="p3_worker_ledger"

def run(admin,root,source):
    from psycopg import sql,errors
    report=verify_shape(admin,extended=True,schema="p3_worker",keep=True,source_path=source)
    password=secrets.token_urlsafe(32)
    with admin.transaction():
        admin.execute("SET LOCAL search_path TO p3_worker,pg_catalog")
        admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        admin.execute("REVOKE TEMPORARY ON DATABASE postgres FROM PUBLIC")
        admin.execute(sql.SQL("CREATE ROLE p3_worker_ledger LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}").format(sql.Literal(password)))
        admin.execute("GRANT USAGE ON SCHEMA p3_worker TO p3_worker_ledger")
        admin.execute("GRANT SELECT,INSERT,UPDATE ON worker_orchestrator_runs,worker_orchestrator_steps TO p3_worker_ledger")
        admin.execute("""INSERT INTO worker_orchestrator_runs
          (id,mode,status,started_at,finished_at,created_at,updated_at) VALUES
          ('ORC-999999','execute','completed',%s,%s,%s,%s)""",(STAMP,)*4)
    checks=0
    def denied(fn):
        nonlocal checks
        try:fn()
        except CheckpointConflict:checks+=1
        else:raise AssertionError("Checkpoint conflict expected")
    with RuntimePool(root,ROLE,password,max_size=4,timeout=5) as pool:
        ledger=PrivatePostgresCheckpoints(pool,STEP_ORDER)
        gate=threading.Barrier(4)
        def attempt():
            gate.wait()
            try:return ledger.create(limit=5,actor="fixture",stamp=STAMP)
            except CheckpointConflict:return None
        with ThreadPoolExecutor(max_workers=4) as ex:
            ids=list(ex.map(lambda _:attempt(),range(4)))
        assert ids.count("ORC-1000000")==1 and ids.count(None)==3;checks+=1
        rid="ORC-1000000"
        denied(lambda:ledger.create(limit=1,actor="fixture",stamp="2040-01-01 00:00:00"))
        denied(lambda:ledger.start(rid,2,stamp=STAMP))
        denied(lambda:ledger.close(rid,status="completed",reason=None,stamp=STAMP))
        sid=ledger.start(rid,1,stamp=STAMP)
        assert sid==rid+":01";checks+=1
        denied(lambda:ledger.start(rid,1,stamp=STAMP))
        denied(lambda:ledger.close(rid,status="failed",reason="unknown external outcome",stamp=STAMP))
        # New repository and pool simulate a new process after checkpoint commit.
        with RuntimePool(root,ROLE,password,max_size=1,timeout=5) as another:
            resumed=PrivatePostgresCheckpoints(another,STEP_ORDER)
            denied(lambda:resumed.create(limit=1,actor="fixture",stamp="2040-01-01 00:00:00"))
            with another.transaction(read_only=True) as c:
                assert c.execute("SELECT status FROM worker_orchestrator_steps WHERE id=%s",(sid,)).fetchone()[0]=="running"
                checks+=1
        ledger.finish(rid,1,status="completed",duration=12,result={"ok":True},error=None,stamp=STAMP)
        denied(lambda:ledger.finish(rid,1,status="failed",duration=1,result={},error="late",stamp=STAMP))
        with pool.transaction(read_only=True) as c:
            assert c.execute("SELECT completed_steps FROM worker_orchestrator_runs WHERE id=%s",(rid,)).fetchone()[0]==1
            checks+=1
        ledger.start(rid,2,stamp=STAMP)
        ledger.finish(rid,2,status="failed",duration=1,result={"ok":False},error="fixture failure",stamp=STAMP)
        denied(lambda:ledger.start(rid,3,stamp=STAMP))
        ledger.close(rid,status="failed",reason="fixture failure",stamp=STAMP)
        with pool.transaction(read_only=True) as c:
            rows=c.execute("SELECT status FROM worker_orchestrator_steps WHERE run_id=%s ORDER BY step_index",(rid,)).fetchall()
            assert [r[0] for r in rows]==["completed","failed"]+["skipped"]*(len(STEP_ORDER)-2);checks+=1
        denied(lambda:ledger.start(rid,3,stamp=STAMP))
        rid2=ledger.create(limit=5,actor="fixture",stamp=STAMP)
        assert rid2=="ORC-1000001";checks+=1
        payload={"rows":["合成数据"*1000]*20}
        for index,name in enumerate(STEP_ORDER,1):
            ledger.start(rid2,index,stamp=STAMP)
            ledger.finish(rid2,index,status="completed",duration=1,result=payload if name=="recalculate_today" else {},error=None,stamp=STAMP)
        ledger.close(rid2,status="completed",reason=None,stamp=STAMP)
        with pool.transaction(read_only=True) as c:
            assert tuple(c.execute("SELECT status,completed_steps FROM worker_orchestrator_runs WHERE id=%s",(rid2,)).fetchone())==("completed",len(STEP_ORDER));checks+=1
            raw=c.execute("SELECT result_json FROM worker_orchestrator_steps WHERE run_id=%s AND step_name='recalculate_today'",(rid2,)).fetchone()[0]
            assert json.loads(decode_step("recalculate_today",raw))==payload;checks+=1
        calls=[]
        overrides={}
        def handler(name):
            def execute(limit):
                calls.append(name)
                with pool.transaction(read_only=True) as c:
                    row=c.execute("""SELECT s.status FROM worker_orchestrator_steps s
                        JOIN worker_orchestrator_runs r ON r.id=s.run_id
                        WHERE r.status='running' AND s.step_name=%s""",(name,)).fetchone()
                    assert row[0]=="running"
                return overrides.get(name,{"ok":True})
            return execute
        handlers={name:handler(name) for name in STEP_ORDER}
        def cycle(*,holding=lambda:False,enabled=lambda:True,actor="fixture"):
            calls.clear()
            return run_private_cycle(ledger,handlers,limit=3,requested_by=actor,holding=holding,automation_enabled=enabled)
        result=cycle()
        assert result["ok"] and calls==list(STEP_ORDER);checks+=1
        with pool.transaction(read_only=True) as c:
            raw=c.execute("SELECT result_json FROM worker_orchestrator_runs WHERE id=%s",(result["run_id"],)).fetchone()[0]
            assert json.loads(raw)==result;checks+=1
        overrides["whatsapp_inbound_sync"]={"ok":True,"dependency_paused":True,"error":"fixture unavailable"}
        result=cycle()
        assert result["ok"] and calls==list(STEP_ORDER);checks+=1
        overrides.clear()
        overrides["general_task_worker"]={"ok":True,"lane":{"ok":False,"error":"fixture partial"}}
        result=cycle()
        assert not result["ok"] and result["outcome"]=="partial_failure" and calls==list(STEP_ORDER);checks+=1
        assert result["completed_steps"]==len(STEP_ORDER)-1;checks+=1
        overrides.clear()
        overrides["inbound_sync"]={"ok":False,"error":"fixture fatal"}
        result=cycle()
        assert not result["ok"] and calls==["inbound_sync"];checks+=1
        with pool.transaction(read_only=True) as c:
            statuses=c.execute("SELECT status FROM worker_orchestrator_steps WHERE run_id=%s ORDER BY step_index",(result["run_id"],)).fetchall()
            assert [r[0] for r in statuses]==["failed"]+["skipped"]*(len(STEP_ORDER)-1);checks+=1
        overrides.clear()
        result=cycle(holding=lambda:bool(calls))
        assert result["ok"] and result["release_drained"] and calls==[STEP_ORDER[0]];checks+=1
        result=cycle(holding=lambda:True)
        assert result["ok"] and result["release_drained"] and not calls;checks+=1
        result=cycle(enabled=lambda:False,actor="orchestrator_background")
        assert result["ok"] and calls==[x for x in STEP_ORDER if x in PAUSED_BACKGROUND_ALLOWED_STEPS];checks+=1
        result=cycle(enabled=lambda:False)
        assert result["ok"] and calls==list(STEP_ORDER);checks+=1
        for kwargs,wanted in (
            (dict(provider_retry=3,slots=2,limit=5,due_gate_count=8),("provider_retry",2,"P1")),
            (dict(provider_retry=3,slots=0,limit=5,due_gate_count=8),("provider_cap",0,"P1")),
            (dict(provider_retry=0,slots=5,limit=5,due_gate_count=8,controller_enabled=True),("existing_gate",0,"P2")),
            (dict(provider_retry=0,slots=5,limit=5,controller_enabled=True),("daily_acquisition",0,"P3")),
            (dict(provider_retry=0,slots=5,limit=5,contacts=2),("prospect",5,"P2")),
            (dict(provider_retry=0,slots=5,limit=5),("prospect",5,"P3")),
        ):
            assert prospect_priority(**kwargs)==wanted;checks+=1
        # Check direct DB isolation separately from repository behaviour.
        for statement in ("SELECT * FROM customers","SELECT * FROM email_outbox","UPDATE tasks SET status='done'",
                          "DELETE FROM worker_orchestrator_runs"):
            try:
                with pool.transaction() as c:c.execute(statement)
            except errors.InsufficientPrivilege:checks+=1
            else:raise AssertionError("Unexpected worker ledger privilege")
        # Failed step transaction leaves the durable start unchanged.
        def unknown(limit):
            raise RuntimeError("synthetic unknown outcome")
        handlers[STEP_ORDER[0]]=unknown
        try:cycle()
        except RuntimeError as exc:
            assert str(exc)=="synthetic unknown outcome";checks+=1
        else:raise AssertionError("Unknown step outcome accepted")
        with pool.transaction(read_only=True) as c:
            rid3=c.execute("SELECT id FROM worker_orchestrator_runs WHERE status='running'").fetchone()[0]
            sid3=c.execute("SELECT id FROM worker_orchestrator_steps WHERE run_id=%s AND status='running'",(rid3,)).fetchone()[0]
        try:
            with pool.transaction() as c:
                c.execute("UPDATE worker_orchestrator_steps SET status='completed' WHERE id=%s",(sid3,))
                raise RuntimeError("fixture rollback")
        except RuntimeError:pass
        with pool.transaction(read_only=True) as c:
            assert c.execute("SELECT status FROM worker_orchestrator_steps WHERE id=%s",(sid3,)).fetchone()[0]=="running";checks+=1
        denied(lambda:ledger.create(limit=1,actor="fixture",stamp=STAMP))
        denied(lambda:cycle())
    print(json.dumps({"worker_checkpoint_checks":checks,"mapped_tables":report["ordinary_tables"],
                      "production_rows":0,"external_calls":0}),flush=True)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bin",type=Path,required=True)
    p.add_argument("--schema-source",type=Path)
    args=p.parse_args()
    if not __debug__:p.error("Assertions required")
    with cluster(args.bin) as root,closing(PG.connect(root)) as admin:
        run(admin,root,args.schema_source)

if __name__=="__main__":main()
