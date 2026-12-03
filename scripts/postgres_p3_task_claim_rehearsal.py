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
          due_date,task_type,requires_approval) ON tasks TO p3_task_claim""")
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
            from psycopg.types.json import Jsonb
            import account_limit_config as LIMITS
            capacity_config={"version":5,"mode":"mixed","modes":{"email":"per_account","whatsapp":"company","procurement_daily":"per_account","prospect_daily":"company"},
                             "defaults":{"email":1,"whatsapp":2,"procurement_daily":12,"prospect_daily":50},"history":[]}
            admin.execute("CREATE TABLE approval_runtime_config(id integer PRIMARY KEY CHECK(id=1),configured boolean NOT NULL,payload jsonb NOT NULL)")
            admin.execute("INSERT INTO approval_runtime_config VALUES(1,true,%s)",(Jsonb(capacity_config),))
            admin.execute("GRANT SELECT ON approval_runtime_config TO p3_task_context_reader")
            admin.execute("GRANT SELECT(id,display_name,role,status) ON crm_users TO p3_task_context_reader")
            admin.execute("GRANT SELECT(id,candidate_id,whatsapp,wa_lookup_status,wa_checked_at,wa_lookup_source) ON prospect_contacts TO p3_task_context_reader")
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
                    for uid in ("q-owner-a","q-owner-b"):
                        add("crm_users",id=uid,username=uid+"@example.invalid",display_name=uid,role="sales",status="active")
                    for cid,uid in (("q08-capacity","q-owner-a"),("q11-approval","q-owner-a")):
                        c.execute("UPDATE customers SET owner_user_id="+marker+" WHERE id="+marker,(uid,cid))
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
                    "q06-retry":"auto_future","q07-stale":"stale","q08-capacity":"auto_future",
                    "q09-manual":"needs_human","q11-approval":"awaiting_approval","q12-expired":"blocked",
                    "q13-gate":"auto_future","q14-unknown":"unsupported"}
                assert actual==expected,(actual,expected);checks+=1
                assert [x["id"] for x in pgitems if x["queue"]=="auto_due"]==["q00-early","q01-first","q02-second"];checks+=1
                with closing(db.get_conn(str(root/"queue-fixture.sqlite"))) as local:
                    db.init_db(local);populate(local,"?");local.commit()
                    # Private fixture configuration; never read or update the
                    # actual application's file-based settings.
                    LIMITS.path(local).write_text(json.dumps(capacity_config),encoding="utf-8")
                    old=TWS.queue_snapshot(conn=local)
                    olditems=[x for x in old["items"] if x["id"]!="q12-expired"]
                    assert [(x["id"],x["queue"]) for x in olditems]==[
                        (x["id"],x["queue"]) for x in pgitems
                            if x["id"]!="q12-expired"];checks+=1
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
                from approval_repository import PostgresApprovalRepository
                with reader_pool.transaction(read_only=True) as c:
                    budget=PostgresApprovalRepository(c)
                    a=TWS.ABS.check(c,"email",customer_id="q08-capacity",repository=budget)
                    assert not a["allowed"] and a["remaining"]["email"]==0 and a["block_reason"]=="email_pending_approval_cap";checks+=1
                    assert TWS.ABS.check(c,"whatsapp",customer_id="q08-capacity",repository=budget)["allowed"];checks+=1
                    assert not TWS.ABS.check(c,"email",customer_id="q00-early",repository=budget)["allowed"];checks+=1
                    assert TWS.ABS.check(c,"email",owner_user_id="q-owner-b",repository=budget)["allowed"];checks+=1
                    try:budget.lock()
                    except PermissionError:checks+=1
                    else:raise AssertionError("Read-only capacity attempted reservation")
                with admin.transaction():
                    admin.execute("UPDATE p3_task_claim.email_outbox SET review_held_at=%s WHERE id='q-approval-fixture'",(due,))
                assert next(x for x in queue.snapshot()["items"] if x["id"]=="q08-capacity")["queue"]=="auto_due";checks+=1
                # Queue routing alone does not grant permission to run a draft
                # or reclaim a state the claim repository does not support.
                assert admin.execute("SELECT processing_state FROM p3_task_claim.tasks WHERE id='q08-capacity'").fetchone()[0]=="awaiting_capacity";checks+=1
                from postgres_bounce_readiness import resume_evidence
                def populate_bounce(c,marker):
                    def add(table,**fields):
                        c.execute("INSERT INTO "+table+"("+",".join(fields)+") VALUES("+",".join([marker]*len(fields))+")",tuple(fields.values()))
                    for lane in ("missing","email","wa","lookup","ambiguous","foreign","unverified"):
                        cid="b-"+lane
                        add("customers",id=cid,name=cid,status="active")
                        add("tasks",id=cid,customer_id=cid,action="检查退信并寻找替代联系人",kind="action",is_send=0,
                            status="open",processing_state="needs_human",due_date=due,created_at=due,updated_at=due)
                        if lane=="missing":continue
                        add("email_bounces",id="bounce-"+lane,customer_id=cid,recipient="old@example.invalid",imap_folder="fixture",
                            imap_uidvalidity="1",imap_uid=lane,match_status="applied",bounced_at=due,created_at=due)
                        add("contacts",id="contact-"+lane,customer_id=cid,name="Synthetic",email="alt@example.invalid",
                            verify_result="通过" if lane=="email" else "待核验",
                            whatsapp="+15550100000" if lane in {"wa","lookup","ambiguous","foreign","unverified"} else None)
                    add("events",id="b-history",customer_id="b-email",channel="email",direction="inbound",bounce_addr="blocked@example.invalid")
                    add("contacts",id="b-blocked",customer_id="b-email",email="blocked@example.invalid",verify_result="通过",is_fallback=1)
                    add("whatsapp_inbound",id="b-in",customer_id="b-wa",contact_id="contact-wa",phone_e164="+15550100000",message_key="b-in",match_status="imported")
                    add("whatsapp_inbound",id="b-cross",customer_id="b-wa",contact_id="contact-foreign",phone_e164="+15550100000",message_key="b-cross",match_status="imported")
                    for lane in ("lookup","ambiguous"):
                        add("prospect_candidates",id="pc-"+lane,company_name="Synthetic",crm_customer_id="b-"+lane)
                        for n in range(1 if lane=="lookup" else 2):
                            add("prospect_contacts",id="pcontact-"+lane+str(n),candidate_id="pc-"+lane,whatsapp="+15550100000",wa_lookup_status="registered")
                with admin.transaction():
                    admin.execute("SET LOCAL search_path TO p3_task_claim,pg_catalog")
                    populate_bounce(admin,"%s")
                with closing(db.get_conn(str(root/"queue-fixture.sqlite"))) as local:
                    populate_bounce(local,"?");local.commit()
                    with reader_pool.transaction(read_only=True) as c:
                        for lane in ("missing","email","wa","lookup","ambiguous","foreign","unverified"):
                            tid="b-"+lane
                            task=dict(c.execute("SELECT * FROM tasks WHERE id=%s",(tid,)).fetchone())
                            actual=resume_evidence(c,task)
                            expected=TWS._bounce_recovery_resume_evidence(local,task)
                            assert actual==expected,(lane,actual,expected);checks+=1
                            assert actual["ready"]==(lane in {"email","wa","lookup"});checks+=1
                            if lane=="email":assert actual["contact_id"]=="contact-email";checks+=1
                b_routes={x["id"]:x["queue"] for x in queue.snapshot()["items"] if x["id"].startswith("b-")}
                assert b_routes=={"b-"+lane:("auto_due" if lane in {"email","wa","lookup"} else "needs_human") for lane in ("missing","email","wa","lookup","ambiguous","foreign","unverified")},b_routes;checks+=1
                assert admin.execute("SELECT count(*) FROM p3_task_claim.tasks WHERE id LIKE 'b-%' AND processing_state='needs_human'").fetchone()[0]==7;checks+=1
                import postgres_p3_low_frequency as LOW_SCHEMA
                from postgres_low_frequency_worker import PrivateLowFrequencyWorker
                import task_rule_policy as TRP
                with admin.transaction():
                    LOW_SCHEMA.install(admin)
                    for name,state,retry,days,status in (
                        ("lf-roll","deferred",early,60,"已发邮件"),
                        ("lf-future","deferred",future,30,"已发邮件"),
                        ("lf-pause","idle",None,30,"暂停"),
                        ("lf-evidence","idle",None,30,"已发邮件"),
                        ("lf-rollback","idle",None,30,"已发邮件"),
                    ):
                        created=(TWS._dt(due)-datetime.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
                        admin.execute("INSERT INTO customers(id,name,status) VALUES(%s,%s,%s)",(name,name,status))
                        policy=TRP.normalize_task_rule(task_type="low_frequency_review",policy=TWS.LOW_FREQUENCY_POLICY,
                            requires_approval=False)["policy_json"]
                        admin.execute("""INSERT INTO tasks(id,customer_id,action,kind,is_send,status,processing_state,worker_state,
                            task_type,rule_version,policy_json,requires_approval,auto_policy,due_date,created_at,updated_at,next_worker_at)
                            VALUES(%s,%s,%s,'waiting',0,'open',%s,'pending','low_frequency_review','task-rule-v1',%s,0,
                            'low_frequency',%s,%s,%s,%s)""",(name,name,TWS.LOW_FREQUENCY_ACTION,state,policy,due,created,due,retry))
                    admin.execute("""INSERT INTO change_log(entity,entity_id,field,actor,new_value,changed_at)
                       VALUES('customers','lf-evidence','notes','web','synthetic new evidence',%s)""",(future,))
                low=PrivateLowFrequencyWorker(repo,executor.reader)
                for tid in ("lf-future","lf-pause","lf-evidence"):
                    assert not low.run_one([(tid,due)],worker="low",run="low-run",request_id=tid)["executed"];checks+=1
                result=low.run_one([("lf-roll",due)],worker="low",run="low-run",request_id="lf-roll")
                assert result["executed"] and result["interval_days"]==60,result;checks+=1
                assert result["next_due_date"][:10]==(TWS._now()+datetime.timedelta(days=60)).strftime("%Y-%m-%d");checks+=1
                successor=dict(admin.execute("SELECT * FROM p3_task_claim.tasks WHERE id=%s",(result["next_task_id"],)).fetchone())
                assert successor["source_task_id"]=="lf-roll" and successor["is_send"]==0 and successor["kind"]=="waiting";checks+=1
                assert successor["next_worker_at"]==successor["due_date"]==successor["trigger_at"] and successor["worker_state"]=="pending";checks+=1
                assert TWS._structured_policy(successor)==TWS._structured_policy(dict(admin.execute("SELECT * FROM p3_task_claim.tasks WHERE id='lf-roll'").fetchone()));checks+=1
                assert admin.execute("SELECT status FROM p3_task_claim.tasks WHERE id='lf-roll'").fetchone()[0]=="done";checks+=1
                assert admin.execute("SELECT status FROM p3_task_claim.customers WHERE id='lf-roll'").fetchone()[0]=="已发邮件";checks+=1
                assert not low.run_one([("lf-roll",due)],worker="low",run="low-run",request_id="lf-roll")["executed"];checks+=1
                assert admin.execute("SELECT count(*) FROM p3_task_claim.tasks WHERE source_task_id='lf-roll'").fetchone()[0]==1;checks+=1
                assert admin.execute("SELECT count(*) FROM p3_task_claim.change_log WHERE entity_id='lf-roll' AND worker_run_id='low-run'").fetchone()[0]==1;checks+=1
                with admin.transaction():
                    admin.execute("ALTER TABLE p3_task_claim.change_log ADD CONSTRAINT fixture_low_failure CHECK(entity_id IS DISTINCT FROM 'lf-rollback')")
                try:queue.run_low_frequency(low,worker="low",run="low-run",request_id="lf-failure")
                except errors.CheckViolation:checks+=1
                else:raise AssertionError("Expected low-frequency audit rollback")
                with admin.transaction():
                    admin.execute("ALTER TABLE p3_task_claim.change_log DROP CONSTRAINT fixture_low_failure")
                    assert tuple(admin.execute("SELECT status,processing_state FROM p3_task_claim.tasks WHERE id='lf-rollback'").fetchone())==("open","claimed");checks+=1
                    assert not admin.execute("SELECT 1 FROM p3_task_claim.tasks WHERE source_task_id='lf-rollback'").fetchone();checks+=1
                    assert not admin.execute("SELECT 1 FROM p3_task_claim.task_claim_operations WHERE operation_id='lf-failure:roll'").fetchone();checks+=1
                import postgres_p3_pause as PAUSE_SCHEMA
                from postgres_pause_worker import PrivatePauseWorker
                with admin.transaction():
                    PAUSE_SCHEMA.install(admin)
                    for name,status,typ,action in (
                        ("pause-ok","已发邮件","internal_review","内部复核，无新变化则暂停"),
                        ("pause-rule","已发WhatsApp","pause_if_no_reply","无新变化则暂停"),
                        ("pause-quote","样品/报价中","internal_review","内部复核，无新变化则暂停"),
                        ("pause-evidence","已发邮件","internal_review","内部复核，无新变化则暂停"),
                        ("pause-opportunity","已发邮件","internal_review","内部复核，无新变化则暂停"),
                        ("pause-other","已发邮件","internal_review","内部复核，无新变化则暂停"),
                        ("pause-draft","已发邮件","internal_review","内部复核，无新变化则暂停"),
                        ("pause-changed","已发邮件","internal_review","内部复核，无新变化则暂停"),
                        ("pause-rollback","已双渠道发送","internal_review","内部复核，无新变化则暂停"),
                        ("pause-no-explicit","已发邮件","internal_review","内部复核是否出现新项目"),
                    ):
                        admin.execute("INSERT INTO customers(id,name,status) VALUES(%s,%s,%s)",(name,name,status))
                        policy=TRP.normalize_task_rule(task_type=typ,policy={"on_no_reply":"pause_customer","requires_approval":False},
                            requires_approval=False)["policy_json"]
                        admin.execute("""INSERT INTO tasks(id,customer_id,action,kind,is_send,status,processing_state,worker_state,
                            task_type,rule_version,policy_json,requires_approval,auto_policy,due_date,created_at,updated_at)
                            VALUES(%s,%s,%s,'action',0,'open','idle','auto_ready',%s,'task-rule-v1',%s,0,
                            'pause_customer',%s,%s,%s)""",(name,name,action,typ,policy,due,early,due))
                    admin.execute("""INSERT INTO change_log(entity,entity_id,field,actor,new_value,changed_at)
                       VALUES('customers','pause-evidence','notes','web','synthetic new evidence',%s)""",(future,))
                    admin.execute("INSERT INTO sales_opportunities(id,customer_id,title,stage,created_at,updated_at) VALUES('pause-opp-fixture','pause-opportunity','Synthetic opportunity','researching',%s,%s)",(early,early))
                    admin.execute("INSERT INTO tasks(id,customer_id,action,status,kind) VALUES('pause-other-work','pause-other','Synthetic separate task','open','action')")
                    admin.execute("INSERT INTO email_outbox(id,customer_id,status,approval_status) VALUES('pause-draft-fixture','pause-draft','draft','awaiting_approval')")
                pause=PrivatePauseWorker(repo,executor.reader)
                for tid in ("pause-quote","pause-evidence","pause-opportunity","pause-other","pause-draft","pause-no-explicit"):
                    assert not pause.run_one([(tid,due)],worker="pause",run="pause-run",request_id=tid)["executed"],tid;checks+=1
                    assert admin.execute("SELECT processing_state FROM p3_task_claim.tasks WHERE id=%s",(tid,)).fetchone()[0]=="idle";checks+=1
                result=pause.run_one([("pause-ok",due)],worker="pause",run="pause-run",request_id="pause-ok")
                assert result["executed"] and result["customer_status_before"]=="已发邮件",result;checks+=1
                assert admin.execute("SELECT status FROM p3_task_claim.customers WHERE id='pause-ok'").fetchone()[0]=="暂停";checks+=1
                assert tuple(admin.execute("SELECT status,processing_state,claimed_by FROM p3_task_claim.tasks WHERE id='pause-ok'").fetchone())==("done","done",None);checks+=1
                assert admin.execute("SELECT count(*) FROM p3_task_claim.change_log WHERE entity_id='pause-ok' AND worker_run_id='pause-run'").fetchone()[0]==2;checks+=1
                assert not pause.run_one([("pause-ok",due)],worker="pause",run="pause-run",request_id="pause-ok")["executed"];checks+=1
                result=pause.run_one([("pause-rule",due)],worker="pause",run="pause-run",request_id="pause-rule")
                assert result["executed"] and result["customer_status_before"]=="已发WhatsApp";checks+=1
                claim=repo.claim([("pause-changed",due)],worker="pause",run="pause-run",request_id="pause-changed")
                assert claim["state"]=="claimed"
                with admin.transaction():
                    admin.execute("""INSERT INTO p3_task_claim.change_log(entity,entity_id,field,actor,new_value,changed_at)
                        VALUES('customers','pause-changed','notes','web','synthetic new evidence',%s)""",(future,))
                assert not pause.finish_claim("pause-changed",claim["token"],worker="pause",run="pause-run",request_id="pause-changed")["executed"];checks+=1
                assert admin.execute("SELECT status FROM p3_task_claim.customers WHERE id='pause-changed'").fetchone()[0]=="已发邮件";checks+=1
                with admin.transaction():
                    admin.execute("ALTER TABLE p3_task_claim.change_log ADD CONSTRAINT fixture_pause_failure CHECK(NOT (entity='customers' AND entity_id='pause-rollback'))")
                try:queue.run_pause(pause,worker="pause",run="pause-run",request_id="pause-failure")
                except errors.CheckViolation:checks+=1
                else:raise AssertionError("Expected customer audit rollback")
                with admin.transaction():
                    admin.execute("ALTER TABLE p3_task_claim.change_log DROP CONSTRAINT fixture_pause_failure")
                    assert admin.execute("SELECT status FROM p3_task_claim.customers WHERE id='pause-rollback'").fetchone()[0]=="已双渠道发送";checks+=1
                    assert tuple(admin.execute("SELECT status,processing_state FROM p3_task_claim.tasks WHERE id='pause-rollback'").fetchone())==("open","claimed");checks+=1
                    assert not admin.execute("SELECT 1 FROM p3_task_claim.change_log WHERE entity_id='pause-rollback' AND worker_run_id='pause-run'").fetchone();checks+=1
                    assert not admin.execute("SELECT 1 FROM p3_task_claim.task_claim_operations WHERE operation_id='pause-failure:pause'").fetchone();checks+=1
                from postgres_general_task_worker import PrivateGeneralTaskWorker
                import postgres_p3_general_task_worker as GENERAL_SCHEMA
                from postgres_orchestrator_executor import run_private_cycle
                from orchestrator_checkpoint_repository import PrivatePostgresCheckpoints
                from worker_orchestrator_service import STEP_ORDER
                ledger_password=secrets.token_urlsafe(32)
                with admin.transaction():
                    GENERAL_SCHEMA.install(admin)
                    for i,name,typ,kind,action,policy in (
                        (0,"mix-unadapted","contact_research","action","核实采购联系人",{"requires_approval":False}),
                        (1,"mix-low","low_frequency_review","waiting",TWS.LOW_FREQUENCY_ACTION,TWS.LOW_FREQUENCY_POLICY),
                        (2,"mix-pause","internal_review","action","内部复核，无新变化则暂停",{"on_no_reply":"pause_customer","requires_approval":False}),
                        (3,"mix-review","internal_review","action","内部复核是否出现新项目",{"requires_approval":False}),
                        (4,"mix-next","internal_review","action","内部复核是否出现新项目",{"requires_approval":False}),
                    ):
                        stamp=(TWS._dt(early)-datetime.timedelta(hours=10-i)).strftime("%Y-%m-%d %H:%M:%S")
                        admin.execute("INSERT INTO customers(id,name,status) VALUES(%s,%s,'已发邮件')",(name,name))
                        normalized=TRP.normalize_task_rule(task_type=typ,policy=policy,requires_approval=False)["policy_json"]
                        admin.execute("""INSERT INTO tasks(id,customer_id,action,kind,is_send,status,processing_state,worker_state,
                            task_type,rule_version,policy_json,requires_approval,due_date,created_at,updated_at)
                            VALUES(%s,%s,%s,%s,0,'open','idle','auto_ready',%s,'task-rule-v1',%s,0,%s,%s,%s)""",
                            (name,name,action,kind,typ,normalized,stamp,stamp,stamp))
                    admin.execute("CREATE SCHEMA p3_worker")
                    for table in ("worker_orchestrator_runs","worker_orchestrator_steps"):
                        admin.execute(sql.SQL("CREATE TABLE p3_worker.{} (LIKE p3_task_claim.{} INCLUDING ALL)").format(sql.Identifier(table),sql.Identifier(table)))
                    admin.execute("ALTER TABLE p3_worker.worker_orchestrator_steps ADD FOREIGN KEY(run_id) REFERENCES p3_worker.worker_orchestrator_runs(id)")
                    admin.execute(sql.SQL("CREATE ROLE p3_worker_ledger LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}").format(sql.Literal(ledger_password)))
                    admin.execute("GRANT USAGE ON SCHEMA p3_worker TO p3_worker_ledger")
                    admin.execute("GRANT SELECT,INSERT,UPDATE ON p3_worker.worker_orchestrator_runs,p3_worker.worker_orchestrator_steps TO p3_worker_ledger")
                general=PrivateGeneralTaskWorker(queue,repo)
                with RuntimePool(root,"p3_worker_ledger",ledger_password,max_size=2,timeout=5) as ledger_pool:
                    ledger=PrivatePostgresCheckpoints(ledger_pool,STEP_ORDER)
                    handlers={name:lambda cap:{"ok":True,"fixture":True} for name in STEP_ORDER if name!="general_task_worker"}
                    cycle=run_private_cycle(ledger,handlers,limit=3,requested_by="fixture",holding=lambda:False,
                        automation_enabled=lambda:True,general_task_worker=general)
                    assert cycle["ok"] and cycle["completed_steps"]==len(STEP_ORDER);checks+=1
                    rid=cycle["run_id"]
                    result=next(x["result"] for x in cycle["steps"] if x["name"]=="general_task_worker")
                    assert result["executed_count"]==3,result;checks+=1
                    assert [x["task_id"] for x in result["items"]]==["mix-low","mix-pause","mix-review"],result;checks+=1
                    assert [x["action"] for x in result["items"]]==["moved_to_low_frequency","paused_customer_and_closed_task","completed_internal_review"];checks+=1
                    assert {"id":"mix-unadapted","reason":"handler_not_adapted"} in result["skipped"];checks+=1
                    assert admin.execute("SELECT count(*) FROM p3_task_claim.change_log WHERE worker_run_id=%s",(rid,)).fetchone()[0]==4;checks+=1
                    assert admin.execute("SELECT count(*) FROM p3_task_claim.task_claim_requests WHERE run_id=%s AND release_state='done'",(rid,)).fetchone()[0]==3;checks+=1
                    assert admin.execute("SELECT status FROM p3_task_claim.tasks WHERE id='mix-next'").fetchone()[0]=="open";checks+=1
                    assert general.run(3,run_id=rid,holding=lambda:False)=={**result,"replayed":True};checks+=1
                    conflict(lambda:general.run(4,run_id=rid,holding=lambda:False))
                    assert general.run(1,run_id="fixture-drain",holding=lambda:True)["release_drained"];checks+=1
                    assert admin.execute("SELECT status FROM p3_task_claim.tasks WHERE id='mix-next'").fetchone()[0]=="open";checks+=1
                    # Hold a real admitted batch open at its first drain
                    # boundary; a different run must not start concurrently.
                    entered=threading.Event()
                    resume=threading.Event()
                    def hold_batch():
                        entered.set()
                        if not resume.wait(5):raise RuntimeError("Fixture barrier timeout")
                        return True
                    with ThreadPoolExecutor(max_workers=1) as ex:
                        job=ex.submit(general.run,1,run_id="fixture-live",holding=hold_batch)
                        try:
                            assert entered.wait(5);checks+=1
                            conflict(lambda:general.run(1,run_id="fixture-concurrent",holding=lambda:False))
                            conflict(lambda:general.run(1,run_id="fixture-live",holding=lambda:False))
                        finally:resume.set()
                        assert job.result()["release_drained"];checks+=1
                    with admin.transaction():
                        admin.execute("ALTER TABLE p3_task_claim.change_log ADD CONSTRAINT fixture_batch_failure CHECK(entity_id IS DISTINCT FROM 'mix-next')")
                    try:
                        run_private_cycle(ledger,handlers,limit=1,requested_by="fixture",holding=lambda:False,
                            automation_enabled=lambda:True,general_task_worker=general)
                    except errors.CheckViolation:checks+=1
                    else:raise AssertionError("Expected real batch failure")
                    unresolved=admin.execute("SELECT id FROM p3_worker.worker_orchestrator_runs WHERE status='running'").fetchone()[0]
                    assert admin.execute("SELECT status FROM p3_task_claim.local_task_batches WHERE run_id=%s",(unresolved,)).fetchone()[0]=="running";checks+=1
                    assert admin.execute("SELECT status FROM p3_worker.worker_orchestrator_steps WHERE run_id=%s AND step_name='general_task_worker'",(unresolved,)).fetchone()[0]=="running";checks+=1
                    assert tuple(admin.execute("SELECT status,processing_state FROM p3_task_claim.tasks WHERE id='mix-next'").fetchone())==("open","claimed");checks+=1
                    conflict(lambda:general.run(1,run_id=unresolved,holding=lambda:False))
                    conflict(lambda:general.run(1,run_id="fixture-new-after-failure",holding=lambda:False))
                    assert not admin.execute("SELECT 1 FROM p3_task_claim.local_task_batches WHERE run_id='fixture-new-after-failure'").fetchone();checks+=1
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
