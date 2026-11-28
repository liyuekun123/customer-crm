"""Real PG synthetic task claim/release and idempotency rehearsal."""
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
from task_claim_repository import PrivateTaskClaims,TaskClaimConflict
import postgres_p3_task_lifecycle as LIFECYCLE
import postgres_p3_internal_review as REVIEW_SCHEMA
from postgres_internal_review_worker import PrivateInternalReviewWorker
from postgres_task_context import PrivateTaskContext,CONTEXT_TABLES

ROLE="p3_task_claim"
STAMP="2020-01-01 00:00:00"
FUTURE="2099-01-01 00:00:00"

def run(admin,root,source):
    from psycopg import sql,errors
    report=verify_shape(admin,extended=True,schema=ROLE,keep=True,source_path=source)
    password=secrets.token_urlsafe(32)
    reader_password=secrets.token_urlsafe(32)
    with admin.transaction():
        admin.execute("SET LOCAL search_path TO p3_task_claim,pg_catalog")
        admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        admin.execute("REVOKE TEMPORARY ON DATABASE postgres FROM PUBLIC")
        admin.execute(sql.SQL("CREATE ROLE p3_task_claim LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}").format(sql.Literal(password)))
        admin.execute("GRANT USAGE ON SCHEMA p3_task_claim TO p3_task_claim")
        admin.execute("""CREATE TABLE task_claim_requests(
           request_id text PRIMARY KEY,fingerprint text NOT NULL,task_id text REFERENCES tasks(id),
           token text UNIQUE,worker text NOT NULL,run_id text NOT NULL,state text NOT NULL
           CHECK(state IN ('empty','claimed','released')),created_at text NOT NULL,
           release_state text,retry_at text,
           CHECK((state='empty')=(task_id IS NULL)),CHECK((task_id IS NULL)=(token IS NULL)))""")
        admin.execute("CREATE UNIQUE INDEX task_claim_one_active ON task_claim_requests(task_id) WHERE state='claimed'")
        admin.execute("GRANT SELECT,INSERT ON task_claim_requests TO p3_task_claim")
        admin.execute("GRANT UPDATE(state,release_state,retry_at) ON task_claim_requests TO p3_task_claim")
        admin.execute("""GRANT SELECT(id,customer_id,updated_at,status,kind,is_send,processing_state,
          worker_state,claimed_by,claimed_at,lease_until,last_run_id,last_worker_at,next_worker_at,
          due_date,task_type) ON tasks TO p3_task_claim""")
        admin.execute("GRANT UPDATE(claimed_by,claimed_at,lease_until,last_run_id,processing_state,last_worker_at,updated_at,next_worker_at) ON tasks TO p3_task_claim")
        admin.execute("GRANT SELECT(id,excluded,merged_into,status) ON customers TO p3_task_claim")
        admin.execute("INSERT INTO customers(id,name,status) VALUES('c','Fixture','active'),('paused','Fixture paused','暂停')")
        for name,state,retry,due,customer,typ,worker,lease in (
            ("high","idle",None,STAMP,"c","internal_review",None,None),
            ("low","idle",None,STAMP,"c","internal_review",None,None),
            ("race","idle",None,STAMP,"c","internal_review",None,None),
            ("future","idle",None,FUTURE,"c","internal_review",None,None),
            ("deferred","deferred",FUTURE,STAMP,"c","internal_review",None,None),
            ("missing","deferred",None,STAMP,"c","internal_review",None,None),
            ("ready","deferred",STAMP,STAMP,"c","internal_review",None,None),
            ("expired","claimed",None,STAMP,"c","internal_review","old",STAMP),
            ("approval","awaiting_approval",None,STAMP,"c","internal_review",None,None),
            ("frozen","loop_frozen",None,STAMP,"c","internal_review",None,None),
            ("provider","provider_paused",None,STAMP,"c","internal_review",None,None),
            ("human","needs_human",None,STAMP,"c","internal_review",None,None),
            ("paused","idle",None,STAMP,"paused","internal_review",None,None),
            ("dedicated","idle",None,STAMP,"c","prospect_post_promotion_v3",None,None),
            ("locked","idle",None,STAMP,"c","internal_review",None,None),
            ("rollback","idle",None,STAMP,"c","internal_review",None,None),
            ("stale","idle",None,STAMP,"c","internal_review",None,None),
            ("renew","idle",None,STAMP,"c","internal_review",None,None),
            ("complete","idle",None,STAMP,"c","internal_review",None,None),
            ("linked","idle",None,STAMP,"c","internal_review",None,None),
            ("other_type","idle",None,STAMP,"c","contact_research",None,None),
            ("audit_rollback","idle",None,STAMP,"c","internal_review",None,None),
            ("terminal_race","idle",None,STAMP,"c","internal_review",None,None),
        ):
            admin.execute("""INSERT INTO tasks(id,customer_id,processing_state,next_worker_at,due_date,
               task_type,claimed_by,lease_until,updated_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
               (name,customer,state,retry,due,typ,worker,lease,STAMP))
        LIFECYCLE.install(admin)
        admin.execute("INSERT INTO email_outbox(id,customer_id,task_id,status) VALUES('fixture-linked','c','linked','cancelled')")
    checks=0
    def conflict(fn):
        nonlocal checks
        try:fn()
        except TaskClaimConflict:checks+=1
        else:raise AssertionError("Expected task claim conflict")
    with RuntimePool(root,ROLE,password,max_size=4,timeout=5) as pool:
        repo=PrivateTaskClaims(pool)
        def claim(ids,request,worker="w",run="r"):
            return repo.claim([(x,STAMP) for x in ids],worker=worker,run=run,request_id=request)
        for name in ("future","deferred","missing","expired","approval","frozen","provider","human","paused","dedicated"):
            assert claim([name],name)["state"]=="empty";checks+=1
        assert repo.claim([("stale","wrong")],worker="w",run="r",request_id="stale")["state"]=="empty";checks+=1
        first=claim(["high","low"],"first")
        assert first["task_id"]=="high";checks+=1
        assert claim(["high","low"],"first")=={**first,"replayed":True};checks+=1
        conflict(lambda:claim(["low","high"],"first"))
        conflict(lambda:repo.release(first["token"],worker="w",run="wrong"))
        assert repo.release(first["token"],worker="w",run="r",state="deferred",next_worker_at=FUTURE)
        assert not repo.release(first["token"],worker="w",run="r",state="deferred",next_worker_at=FUTURE)
        checks+=2
        conflict(lambda:repo.release(first["token"],worker="w",run="r"))
        assert claim(["high","low"],"second")["task_id"]=="low";checks+=1
        assert claim(["ready"],"ready")["task_id"]=="ready";checks+=1
        barrier=threading.Barrier(4)
        def race(i):
            barrier.wait()
            return claim(["race"],"race-"+str(i),worker="w-"+str(i))
        with ThreadPoolExecutor(max_workers=4) as ex:results=list(ex.map(race,range(4)))
        assert sum(r["state"]=="claimed" for r in results)==1;checks+=1
        # A row locked by another transaction is skipped, not modified.
        with admin.transaction():
            admin.execute("SELECT id FROM p3_task_claim.tasks WHERE id='locked' FOR UPDATE")
            assert claim(["locked"],"locked")["state"]=="empty";checks+=1
        # Committed claim persists after a new pool is established.
        with RuntimePool(root,ROLE,password,max_size=1,timeout=5) as second:
            assert PrivateTaskClaims(second).claim([("high",STAMP),("low",STAMP)],worker="w",run="r",request_id="first")["state"]=="released";checks+=1
        for statement in ("SELECT * FROM email_outbox","UPDATE tasks SET status='done'","UPDATE customers SET status='active'","DELETE FROM task_claim_requests"):
            try:
                with pool.transaction() as c:c.execute(statement)
            except errors.InsufficientPrivilege:checks+=1
            else:raise AssertionError("Unexpected task claim role privilege")
        with admin.transaction():
            admin.execute("UPDATE p3_task_claim.tasks SET lease_until=%s WHERE id='ready'",(STAMP,))
        with pool.transaction(read_only=True) as c:
            token=c.execute("SELECT token FROM task_claim_requests WHERE request_id='ready'").fetchone()[0]
        conflict(lambda:repo.release(token,worker="w",run="r"))
        assert claim(["ready"],"new-ready")["state"]=="empty";checks+=1
        # Roll back a claim mutation before the request ledger is written.
        from unittest.mock import patch
        execute=repo._execute
        def abort(c,statement,**kwargs):
            execute(c,statement,**kwargs)
            raise RuntimeError("synthetic transaction abort")
        with patch.object(repo,"_execute",side_effect=abort):
            try:claim(["rollback"],"rollback")
            except RuntimeError as exc:
                assert str(exc)=="synthetic transaction abort";checks+=1
            else:raise AssertionError("Expected transaction abort")
        with pool.transaction(read_only=True) as c:
            assert c.execute("SELECT processing_state FROM tasks WHERE id='rollback'").fetchone()[0]=="idle"
            assert not c.execute("SELECT 1 FROM task_claim_requests WHERE request_id='rollback'").fetchone()
            checks+=1
        retried=claim(["rollback"],"rollback")
        assert retried["state"]=="claimed";checks+=1
        for retry in (None,STAMP,FUTURE+"+08:00"):
            try:repo.release(retried["token"],worker="w",run="r",state="deferred",next_worker_at=retry)
            except ValueError:checks+=1
            else:raise AssertionError("Invalid defer time accepted")
        assert repo.release(retried["token"],worker="w",run="r",state="needs_human")
        assert claim(["rollback"],"after-human")["state"]=="empty";checks+=1
        renewing=claim(["renew"],"renew-claim")["token"]
        with pool.transaction(read_only=True) as c:
            before=c.execute("SELECT lease_until FROM tasks WHERE id='renew'").fetchone()[0]
        expiry=repo.renew(renewing,worker="w",run="r",request_id="renew-1",lease_seconds=600)
        assert expiry>before;checks+=1
        assert repo.renew(renewing,worker="w",run="r",request_id="renew-1",lease_seconds=600)==expiry;checks+=1
        conflict(lambda:repo.renew(renewing,worker="w",run="r",request_id="renew-1",lease_seconds=601))
        conflict(lambda:repo.renew(renewing,worker="w",run="old",request_id="renew-2"))
        conflict(lambda:repo.quarantine_expired(renewing,worker="w",run="r",request_id="early",reason="still live"))
        assert repo.release(renewing,worker="w",run="r")
        conflict(lambda:repo.renew(renewing,worker="w",run="r",request_id="renew-3"))
        conflict(lambda:repo.renew(token,worker="w",run="r",request_id="expired-renew"))
        assert repo.quarantine_expired(token,worker="w",run="r",request_id="quarantine",reason="unknown execution outcome")=="needs_human";checks+=1
        assert repo.quarantine_expired(token,worker="w",run="r",request_id="quarantine",reason="unknown execution outcome")=="needs_human";checks+=1
        conflict(lambda:repo.release(token,worker="w",run="r"))
        assert claim(["ready"],"quarantine-reclaim")["state"]=="empty";checks+=1
        finished=claim(["complete"],"complete-claim")["token"]
        assert repo.complete_internal_review(finished,worker="w",run="r",request_id="complete",reason="synthetic review verified")=="done";checks+=1
        assert repo.complete_internal_review(finished,worker="w",run="r",request_id="complete",reason="synthetic review verified")=="done";checks+=1
        conflict(lambda:repo.complete_internal_review(finished,worker="w",run="r",request_id="complete",reason="changed reason"))
        conflict(lambda:repo.complete_internal_review(finished,worker="w",run="r",request_id="complete-again",reason="duplicate"))
        for name in ("linked","other_type"):
            t=claim([name],name+"-claim")["token"]
            conflict(lambda:repo.complete_internal_review(t,worker="w",run="r",request_id=name+"-done",reason="not eligible"))
        pending=claim(["audit_rollback"],"audit-claim")["token"]
        # Force an actual database audit insertion failure, then prove
        # task, request and operation ledger all retain their prior state.
        with admin.transaction():
            admin.execute("ALTER TABLE p3_task_claim.change_log ADD CONSTRAINT fixture_audit_failure CHECK(reason IS DISTINCT FROM 'fixture forced failure')")
        conflict(lambda:repo.complete_internal_review(pending,worker="w",run="r",request_id="audit-failed",reason="fixture forced failure"))
        with admin.transaction():
            admin.execute("ALTER TABLE p3_task_claim.change_log DROP CONSTRAINT fixture_audit_failure")
            assert admin.execute("SELECT status,processing_state FROM p3_task_claim.tasks WHERE id='audit_rollback'").fetchone()[0:2]==("open","claimed")
            assert admin.execute("SELECT state FROM p3_task_claim.task_claim_requests WHERE token=%s",(pending,)).fetchone()[0]=="claimed"
            assert not admin.execute("SELECT 1 FROM p3_task_claim.task_claim_operations WHERE operation_id='audit-failed'").fetchone()
            checks+=1
            assert admin.execute("SELECT count(*) FROM p3_task_claim.change_log WHERE entity_id IN ('renew','ready','complete')").fetchone()[0]==3;checks+=1
        for statement in ("INSERT INTO change_log(entity) VALUES('forbidden')",
                          "DELETE FROM task_claim_operations","UPDATE task_claim_operations SET outcome='done'"):
            try:
                with pool.transaction() as c:c.execute(statement)
            except errors.InsufficientPrivilege:checks+=1
            else:raise AssertionError("Lifecycle audit is directly mutable")
        racing=claim(["terminal_race"],"terminal-claim")["token"]
        barrier=threading.Barrier(2)
        def terminal_race(i):
            barrier.wait()
            try:
                return repo.complete_internal_review(racing,worker="w",run="r",request_id="terminal-"+str(i),reason="fixture review")
            except TaskClaimConflict:return None
        with ThreadPoolExecutor(max_workers=2) as ex:results=list(ex.map(terminal_race,range(2)))
        assert results.count("done")==1 and results.count(None)==1;checks+=1
        assert admin.execute("SELECT count(*) FROM p3_task_claim.change_log WHERE entity_id='terminal_race'").fetchone()[0]==1;checks+=1
        conflict(lambda:repo.renew(racing,worker="w",run="r",request_id="late-renewal"))
        # Independent synthetic business cases exercise the actual local review
        # handler through classification, claim, locked evidence and audit.
        import datetime
        from zoneinfo import ZoneInfo
        from unittest.mock import patch
        import task_work_service as TWS
        due=(datetime.datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)-datetime.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        with admin.transaction():
            REVIEW_SCHEMA.install(admin)
            admin.execute(sql.SQL("CREATE ROLE p3_task_context_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}").format(sql.Literal(reader_password)))
            admin.execute("GRANT USAGE ON SCHEMA p3_task_claim TO p3_task_context_reader")
            admin.execute(sql.SQL("GRANT SELECT ON {} TO p3_task_context_reader").format(sql.SQL(",").join(map(sql.Identifier,CONTEXT_TABLES))))
            admin.execute("GRANT SELECT ON task_gates TO p3_task_context_reader")
            for name,action,approval in (
                ("review_ok","内部复核是否出现新项目",False),
                ("review_mail","内部复核历史邮件",False),
                ("review_contact","内部复核联系人",False),
                ("review_approval","内部复核是否出现新项目",True),
                ("review_changed","内部复核是否出现新项目",False),
                ("review_lock","内部复核是否出现新项目",False),
                ("review_linked","内部复核是否出现新项目",False),
            ):
                admin.execute("INSERT INTO customers(id,name,status) VALUES(%s,%s,'active')",(name,name))
                admin.execute("""INSERT INTO tasks(id,customer_id,kind,is_send,action,status,processing_state,worker_state,
                  task_type,rule_version,policy_json,requires_approval,due_date,created_at,updated_at)
                  VALUES(%s,%s,'action',0,%s,'open','idle','auto_ready','internal_review','task-rule-v1',%s,%s,%s,%s,%s)""",
                  (name,name,action,json.dumps({"requires_approval":approval}),int(approval),due,due,due))
            admin.execute("INSERT INTO email_outbox(id,customer_id,task_id,status) VALUES('fixture-review-linked','review_linked','review_linked','cancelled')")
        with RuntimePool(root,"p3_task_context_reader",reader_password,max_size=2,timeout=5) as reader_pool:
            executor=PrivateInternalReviewWorker(repo,PrivateTaskContext(reader_pool))
            with patch.object(TWS,"get_conn",side_effect=AssertionError("Implicit SQLite connection")):
                for name in ("review_mail","review_contact","review_approval","review_linked"):
                    assert not executor.run_one([(name,due)],worker="local",run="review-run",request_id=name)["executed"];checks+=1
                    assert admin.execute("SELECT processing_state FROM p3_task_claim.tasks WHERE id=%s",(name,)).fetchone()[0]=="idle";checks+=1
                result=executor.run_one([("review_mail",due),("review_ok",due)],worker="local",run="review-run",request_id="review-ok")
                assert result["executed"] and result["action"]=="completed_internal_review";checks+=1
                assert not executor.run_one([("review_ok",due)],worker="local",run="review-run",request_id="review-ok")["executed"];checks+=1
                assert tuple(admin.execute("SELECT status,processing_state FROM p3_task_claim.tasks WHERE id='review_ok'").fetchone())==("done","done");checks+=1
                assert admin.execute("SELECT count(*) FROM p3_task_claim.change_log WHERE entity_id='review_ok' AND worker_run_id='review-run'").fetchone()[0]==1;checks+=1
                claim=repo.claim([("review_changed",due)],worker="local",run="review-run",request_id="review-changed")
                assert claim["state"]=="claimed"
                with admin.transaction():
                    admin.execute("""INSERT INTO p3_task_claim.change_log(entity,entity_id,field,actor,new_value,changed_at)
                       VALUES('customers','review_changed','notes','web','synthetic user change','2099-01-01 00:00:00')""")
                assert not executor.finish_claim("review_changed",claim["token"],worker="local",run="review-run",request_id="review-changed")["executed"];checks+=1
                assert tuple(admin.execute("SELECT status,processing_state FROM p3_task_claim.tasks WHERE id='review_changed'").fetchone())==("open","claimed");checks+=1
                claim=repo.claim([("review_lock",due)],worker="local",run="review-run",request_id="review-lock")
                with admin.transaction():
                    admin.execute("LOCK TABLE p3_task_claim.contacts IN ROW EXCLUSIVE MODE")
                    try:executor.finish_claim("review_lock",claim["token"],worker="local",run="review-run",request_id="review-lock")
                    except errors.LockNotAvailable:checks+=1
                    else:raise AssertionError("Concurrent evidence write fence not enforced")
                assert tuple(admin.execute("SELECT status,processing_state FROM p3_task_claim.tasks WHERE id='review_lock'").fetchone())==("open","claimed");checks+=1
                assert executor.finish_claim("review_lock",claim["token"],worker="local",run="review-run",request_id="review-lock")["executed"];checks+=1
                from postgres_task_queue import PrivateTaskQueue
                from contextlib import closing
                import db
                future=(TWS._now()+datetime.timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
                stale=(TWS._now()-datetime.timedelta(days=TWS.STALE_DAYS+2)).strftime("%Y-%m-%d %H:%M:%S")
                early=(TWS._now()-datetime.timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
                def populate(c,marker):
                    def add(table,**fields):
                        c.execute("INSERT INTO "+table+"("+",".join(fields)+") VALUES("+",".join([marker]*len(fields))+")",tuple(fields.values()))
                    for name,state,when,priority,action,typ,customer_status,retry in (
                        ("q00-early","idle",early,"B","内部复核是否出现新项目","internal_review","active",None),
                        ("q01-first","idle",due,"A","内部复核是否出现新项目","internal_review","active",None),
                        ("q02-second","idle",due,"B","内部复核是否出现新项目","internal_review","active",None),
                        ("q03-future","idle",future,"A","内部复核是否出现新项目","internal_review","active",None),
                        ("q04-paused","idle",due,"A","内部复核是否出现新项目","internal_review","暂停",None),
                        ("q05-missing","deferred",due,"A","内部复核是否出现新项目","internal_review","active",None),
                        ("q06-retry","deferred",due,"A","内部复核是否出现新项目","internal_review","active",future),
                        ("q07-stale","idle",stale,"A","内部复核是否出现新项目","internal_review","active",None),
                        ("q08-capacity","awaiting_capacity",due,"A","内部复核是否出现新项目","internal_review","active",None),
                        ("q09-manual","needs_human",due,"A","电话确认采购负责人",None,"active",None),
                        ("q10-dedicated","idle",due,"A","潜客专用","prospect_post_promotion_v3","active",None),
                        ("q11-approval","idle",due,"A","内部复核是否出现新项目","internal_review","active",None),
                        ("q12-expired","claimed",due,"A","内部复核是否出现新项目","internal_review","active",None),
                        ("q13-gate","idle",due,"A","内部复核是否出现新项目","internal_review","active",None),
                        ("q14-unknown","idle",due,"A","整理一下这个事项",None,"active",None),
                    ):
                        add("customers",id=name,name=name,status=customer_status)
                        fields=dict(id=name,customer_id=name,action=action,kind="action",is_send=0,status="open",
                            processing_state=state,worker_state="auto_ready",task_type=typ,due_date=when,
                            priority=priority,created_at=due,updated_at=due,next_worker_at=retry)
                        if typ:fields.update(rule_version="task-rule-v1",policy_json=json.dumps({"requires_approval":False}),requires_approval=0)
                        if state=="claimed":fields.update(claimed_by="old",lease_until=early)
                        add("tasks",**fields)
                    add("email_outbox",id="q-approval-fixture",customer_id="q11-approval",task_id="q11-approval",status="awaiting_approval",approval_status="awaiting_approval")
                    add("task_gates",id="q-gate-fixture",task_id="q13-gate",customer_id="q13-gate",gate_type="no_contact",gate_source="agent_initial_fixture",entered_at=due,last_checked_at=due,created_at=due,updated_at=due)
                with admin.transaction():
                    admin.execute("SET LOCAL search_path TO p3_task_claim,pg_catalog")
                    populate(admin,"%s")
                queue=PrivateTaskQueue(executor.reader)
                snap=queue.snapshot()
                pgitems=[x for x in snap["items"] if x["id"].startswith("q")]
                actual={x["id"]:x["queue"] for x in pgitems}
                expected={"q00-early":"auto_due","q01-first":"auto_due","q02-second":"auto_due",
                    "q03-future":"auto_future","q04-paused":"paused","q05-missing":"blocked",
                    "q06-retry":"auto_future","q07-stale":"stale","q08-capacity":"unadapted_dependency",
                    "q09-manual":"needs_human","q11-approval":"awaiting_approval","q12-expired":"blocked",
                    "q13-gate":"auto_future","q14-unknown":"unsupported"}
                assert actual==expected,(actual,expected);checks+=1
                assert [x["id"] for x in pgitems if x["queue"]=="auto_due"]==["q00-early","q01-first","q02-second"];checks+=1
                with closing(db.get_conn(str(root/"queue-fixture.sqlite"))) as local:
                    db.init_db(local);populate(local,"?");local.commit()
                    # Capacity lookup is deliberately unresolved in PG. Compare
                    # the actual legacy queue results for all other rows.
                    with patch.object(TWS.ABS,"check",return_value={"allowed":False}):
                        old=TWS.queue_snapshot(conn=local)
                    olditems=[x for x in old["items"] if x["id"] not in {"q08-capacity","q12-expired"}]
                    assert [(x["id"],x["queue"]) for x in olditems]==[
                        (x["id"],x["queue"]) for x in pgitems
                            if x["id"] not in {"q08-capacity","q12-expired"}];checks+=1
                    old_expired=next(x for x in old["items"] if x["id"]=="q12-expired")
                    pg_expired=next(x for x in pgitems if x["id"]=="q12-expired")
                    assert old_expired["queue"]==pg_expired["legacy_queue"]=="auto_due";checks+=1
                assert queue.snapshot(limit=1)["truncated"];checks+=1
                result=queue.run_local_review(executor,worker="queue",run="queue-run",request_id="queue-1")
                assert result["executed"] and result["task_id"]=="q00-early";checks+=1
                result=queue.run_local_review(executor,worker="queue",run="queue-run",request_id="queue-2")
                assert result["executed"] and result["task_id"]=="q01-first";checks+=1
                assert admin.execute("SELECT count(*) FROM p3_task_claim.change_log WHERE worker_run_id='queue-run'").fetchone()[0]==2;checks+=1
                assert admin.execute("SELECT processing_state FROM p3_task_claim.tasks WHERE id='q12-expired'").fetchone()[0]=="claimed";checks+=1
    print(json.dumps({"task_claim_checks":checks,"mapped_tables":report["ordinary_tables"],"production_rows":0,"external_calls":0}),flush=True)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bin",type=Path,required=True)
    p.add_argument("--schema-source",type=Path)
    args=p.parse_args()
    if not __debug__:p.error("Assertions required")
    with cluster(args.bin) as root,closing(PG.connect(root)) as admin:
        run(admin,root,args.schema_source)

if __name__=="__main__":main()
