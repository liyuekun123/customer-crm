#!/usr/bin/env python3
"""Real authenticated non-superuser sessions, bounded pool and fault tests."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing,ExitStack
import json
from pathlib import Path
import threading
import time
from postgres_isolated_rehearsal import cluster,PG,run_cmd
from postgres_runtime_pool import RuntimePool,OutcomeUnknown,error_kind,endpoint
from postgres_p3_permissions import setup,LOGINS


def scalar(c,sql,args=None):return c.execute(sql,args).fetchone()[0]


def rejected(pool,sql,expected,args=None):
    try:
        with pool.transaction() as c:c.execute(sql,args)
    except Exception as e:
        assert getattr(e,"sqlstate",None) in expected,(getattr(e,"sqlstate",None),expected,sql)
        return 1
    raise AssertionError("unexpected success: "+sql)


def verify(root,admin,passwords,bin_dir):
    import psycopg
    # The existing bootstrap session remains available for fault injection;
    # subsequent bootstrap logins are denied. Each app uses SCRAM.
    hba=root/"data/pg_hba.conf"
    hba.write_text("local all crm_rehearsal reject\nlocal all all scram-sha-256\n",encoding="utf-8")
    run_cmd(bin_dir/"pg_ctl","-D",root/"data","reload")
    # SIGHUP reload is asynchronous. Verify the actual rule before tests.
    for _ in range(30):
        try:
            with closing(PG.connect(root)):pass
        except psycopg.OperationalError:break
        time.sleep(.05)
    else:raise AssertionError("bootstrap login still enabled")
    _,bad=endpoint(root,"p3_alice","incorrect-fixture-password")
    try:
        with closing(psycopg.connect(**bad)):pass
    except psycopg.OperationalError:pass
    else:raise AssertionError("incorrect password accepted")
    with ExitStack() as stack:
        pools={r:stack.enter_context(RuntimePool(root,r,passwords[r],max_size=2,max_waiting=12)) for r in LOGINS}
        a,b,config,qa,qb=(pools[r] for r in LOGINS)
        denials=0
        for role,pool in pools.items():
            with pool.transaction(read_only=True) as c:
                assert tuple(c.execute("SELECT session_user,current_user,rolsuper,rolbypassrls FROM pg_roles WHERE rolname=current_user").fetchone())==(role,role,False,False)
        with a.transaction() as c:
            assert scalar(c,"SELECT count(*) FROM customers")==2
            assert c.execute("UPDATE customers SET status='ready' WHERE id='ci'").rowcount==0
            assert c.execute("UPDATE customers SET status='ready' WHERE id='ca'").rowcount==1
            c.execute("INSERT INTO events VALUES('ea','ca','p3_alice','fixture-a')")
        with b.transaction() as c:
            c.execute("INSERT INTO events VALUES('ei','ci','p3_iris','fixture-i')")
            assert scalar(c,"SELECT count(*) FROM events")==1
            assert scalar(c,"SELECT count(*) FROM activity_attribution")==1
        with a.transaction(read_only=True) as c:
            assert scalar(c,"SELECT body FROM events")=="fixture-a"
            assert scalar(c,"SELECT sales_owner_user_id FROM activity_attribution")=="p3_alice"
        for sql,states in [
            ("INSERT INTO events VALUES('fake','ci','p3_alice','fake')",{"42501"}),
            ("INSERT INTO events VALUES('fake','ca','p3_iris','fake')",{"42501"}),
            ("UPDATE customers SET owner_user_id='p3_alice' WHERE id='ci'",{"42501"}),
            ("UPDATE customers SET excluded=1 WHERE id='ca'",{"23514"}),
            ("UPDATE customers SET lifecycle_state='stopped' WHERE id='ca'",{"23514"}),
            ("INSERT INTO lanjing_human_account_decisions(customer_id,decision) VALUES('ca','exclude')",{"42501"}),
            ("UPDATE activity_attribution SET sales_owner_user_id='p3_alice'",{"42501"}),
            ("DELETE FROM active_task_reservations",{"42501"}),
            ("INSERT INTO active_task_reservations VALUES('x','email_outbox','x')",{"42501"}),
            ("UPDATE approval_config SET email_cap=100",{"42501"}),
            ("SELECT set_caps('company',100,100)",{"42501"}),
            ("INSERT INTO email_outbox VALUES('bad','bad','draft','ca','p3_alice','awaiting_approval',NULL)",{"42501"}),
            ("UPDATE email_outbox SET status='sent'",{"42501"}),
            ("UPDATE aq04b_feedback_reviews SET note='x'",{"42501"}),
            ("TRUNCATE email_outbox",{"42501"}),
            ("TRUNCATE active_task_reservations",{"42501"}),
            ("ALTER TABLE email_outbox DISABLE TRIGGER ALL",{"42501"}),
            ("SET session_replication_role=replica",{"42501"}),
            ("SET ROLE p3_guard",{"42501"}),
            ("SET SESSION AUTHORIZATION crm_rehearsal",{"42501"}),
            ("CREATE TEMP TABLE approval_config(id int)",{"42501"}),
            ("CREATE TABLE p3_security.fake(id int)",{"42501"}),
            ("CREATE TABLE public.fake(id int)",{"42501"}),
            ("SELECT * FROM p3_qa.outbox",{"42501"}),
            ("SELECT active_task_guard()",{"42501"}),
        ]:denials+=rejected(a,sql,states)
        # App read-only is real PostgreSQL transaction, not a Python flag.
        try:
            with a.transaction(read_only=True) as c:c.execute("UPDATE customers SET status='other' WHERE id='ca'")
        except psycopg.errors.ReadOnlySqlTransaction:pass
        else:raise AssertionError("read-only bypass")
        with a.transaction() as c:
            assert scalar(c,"SELECT admit('email','ci','wrong','wrong')")=="wrong_owner"
        def admit(i,mode):
            pool,cid=(a,"ca") if i%2==0 else (b,"ci")
            with pool.transaction() as c:return scalar(c,"SELECT admit('email',%s,%s,%s)",(cid,f"{mode}-{i}",f"{mode}-task-{i}"))
        with ThreadPoolExecutor(max_workers=4) as ex:
            results=list(ex.map(lambda i:admit(i,"personal"),range(24)))
        assert results.count("admitted")==8 and results.count("cap")==16
        with a.transaction(read_only=True) as c:
            assert scalar(c,"SELECT count(*) FROM email_outbox")==4
        with b.transaction(read_only=True) as c:
            assert scalar(c,"SELECT count(*) FROM email_outbox")==4
        # Hold only own draft, preserve cross-channel reservation.
        eid=scalar(admin,"SELECT id FROM p3_security.email_outbox WHERE sales_owner_user_id='p3_iris' LIMIT 1")
        with a.transaction() as c:assert scalar(c,"SELECT hold_draft(%s)",(eid,)) is False
        for pool in (a,b):
            with pool.transaction() as c:
                ids=[r[0] for r in c.execute("SELECT id FROM email_outbox")]
                for id_ in ids:assert scalar(c,"SELECT hold_draft(%s)",(id_,))
        with config.transaction() as c:c.execute("SELECT set_caps('company',4,4)")
        with ThreadPoolExecutor(max_workers=4) as ex:
            results=list(ex.map(lambda i:admit(i,"company"),range(24)))
        assert results.count("admitted")==4 and results.count("cap")==20
        # A config change and admission share the same lock; the writer
        # reads the committed new cap, not its pre-lock snapshot.
        started=threading.Event()
        def after_change():
            with a.transaction() as c:
                started.set()
                return scalar(c,"SELECT admit('email','ca','after-config','after-config')")
        with ThreadPoolExecutor(max_workers=1) as ex:
            with config.transaction() as c:
                c.execute("SELECT set_caps('company',0,0)")
                pending=ex.submit(after_change)
                assert started.wait(3)
                time.sleep(.1)
                assert not pending.done()
            assert pending.result(timeout=5)=="cap"
        # Race a pair of actual login roles via guarded draft APIs.
        with config.transaction() as c:c.execute("SELECT set_caps('per_account',100,100)")
        barrier=threading.Barrier(2,timeout=5)
        def race(which):
            pool,cid,channel=(a,"ca","email") if which==0 else (b,"ci","whatsapp")
            try:
                with pool.transaction() as c:
                    barrier.wait()
                    assert scalar(c,"SELECT admit(%s,%s,%s,'cross-task')",(channel,cid,"cross-"+str(which)))=="admitted"
                return 1
            except psycopg.errors.UniqueViolation:return 0
        with ThreadPoolExecutor(max_workers=2) as ex:assert sum(ex.map(race,range(2)))==1
        assert scalar(admin,"SELECT count(*) FROM p3_security.active_task_reservations WHERE task_id='cross-task'")==1
        # Authenticated per-mailbox login; no SET ROLE from a shared superuser.
        denials+=rejected(qa,"SELECT * FROM p3_qb.outbox",{"42501"})
        denials+=rejected(qb,"SELECT * FROM p3_qa.outbox",{"42501"})
        denials+=rejected(qa,"SELECT * FROM p3_security.events",{"42501"})
        denials+=rejected(qa,"UPDATE outbox SET status='scheduled'",{"42501"})
        denials+=rejected(qa,"SET ROLE p3_qb_definer",{"42501"})
        denials+=rejected(qa,"SELECT p3_qb.claim('2026-11-27','scheduled',NULL)",{"42501"})
        for pool in (qa,qb):
            with pool.transaction() as c:
                assert scalar(c,"SELECT claim('2026-11-27','scheduled',NULL)")=="scheduled"
            with pool.transaction() as c:
                assert scalar(c,"SELECT claim('2026-11-27','scheduled',NULL)") is None
                assert scalar(c,"SELECT finish_unknown('scheduled')") is True
                assert scalar(c,"SELECT finish_unknown('scheduled')") is False
                assert scalar(c,"SELECT claim('2026-11-27','immediate','immediate')")=="immediate"
            with pool.transaction(read_only=True) as c:
                assert scalar(c,"SELECT count(*) FROM outbox WHERE attempt_count=1")==2
        denials+=rejected(config,"SELECT * FROM email_outbox",{"42501"})
        denials+=rejected(config,"SELECT admit('email','ca','fake','fake')",{"42501"})
        try:
            with a.transaction() as c:
                c.execute("SET LOCAL row_security=off")
                c.execute("SELECT * FROM events")
        except psycopg.errors.InsufficientPrivilege:denials+=1
        else:raise AssertionError("RLS disabled by application")
        # A valid, independently inserted human decision enables the
        # guarded operation, but application accounts cannot manufacture it.
        admin.execute("INSERT INTO p3_security.customers(id,owner_user_id) VALUES('ca2','p3_alice'),('ca3','p3_alice')")
        admin.execute("INSERT INTO p3_security.lanjing_human_account_decisions(customer_id,decision,approved_at) VALUES('ca3','exclude','2000-01-01 00:00:00')")
        denials+=rejected(a,"UPDATE customers SET excluded=1 WHERE id='ca3'",{"23514"})
        admin.execute("INSERT INTO p3_security.lanjing_human_account_decisions(customer_id,decision,consumed_at) VALUES('ca3','exclude','already-consumed')")
        denials+=rejected(a,"UPDATE customers SET excluded=1 WHERE id='ca3'",{"23514"})
        admin.execute("INSERT INTO p3_security.lanjing_human_account_decisions(customer_id,decision) VALUES('ca3','exclude')")
        with a.transaction() as c:
            assert c.execute("UPDATE customers SET excluded=1 WHERE id='ca3'").rowcount==1
        print(json.dumps({"auth_roles":len(pools),"wrong_password_rejected":True,"bootstrap_new_login_rejected":True,
            "security_denials":denials,"private_events_and_attribution":True,"shared_customer_registry":True,"read_only_enforced":True,
            "personal_admitted":8,"company_admitted":4,"cross_channel_winners":1,"queue_unique_claims":4,"config_change_serialized":True,"expired_consumed_human_approval_refused":True,"valid_human_approval":True}),flush=True)
        # Real lock timeout, query cancellation, deadlock and serialization
        # conflicts under app login, not fabricated exception objects.
        with a.transaction() as c:
            c.execute("UPDATE customers SET status='locked' WHERE id='ca'")
            try:
                with a.transaction() as w:
                    w.execute("SET LOCAL lock_timeout='150ms'")
                    w.execute("UPDATE customers SET status='conflict' WHERE id='ca'")
            except Exception as e:assert error_kind(e)=="lock_timeout"
            else:raise AssertionError("lock timeout missing")
        try:
            with a.transaction() as c:
                c.execute("SET LOCAL statement_timeout='100ms'")
                c.execute("SELECT pg_sleep(1)")
        except Exception as e:assert error_kind(e)=="statement_cancelled"
        else:raise AssertionError("statement timeout missing")
        barrier=threading.Barrier(2,timeout=5)
        def deadlock(i):
            first,second=("ca","ca2") if i==0 else ("ca2","ca")
            try:
                with a.transaction() as c:
                    c.execute("UPDATE customers SET status=%s WHERE id=%s",(f"deadlock-{i}",first))
                    barrier.wait()
                    c.execute("UPDATE customers SET status=%s WHERE id=%s",(f"deadlock-{i}",second))
                return "committed"
            except Exception as e:
                assert getattr(e,"sqlstate",None)=="40P01" and error_kind(e)=="transaction_conflict"
                return "deadlock"
        with ThreadPoolExecutor(max_workers=2) as ex:assert sorted(ex.map(deadlock,range(2)))==["committed","deadlock"]
        barrier=threading.Barrier(2,timeout=5)
        def serial(i):
            try:
                with a.transaction() as c:
                    c.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
                    scalar(c,"SELECT status FROM customers WHERE id='ca'")
                    barrier.wait()
                    c.execute("UPDATE customers SET status=%s WHERE id='ca'",(f"serial-{i}",))
                return "committed"
            except Exception as e:
                assert getattr(e,"sqlstate",None)=="40001" and error_kind(e)=="transaction_conflict"
                return "serialization_conflict"
        with ThreadPoolExecutor(max_workers=2) as ex:assert sorted(ex.map(serial,range(2)))==["committed","serialization_conflict"]
        print(json.dumps({"lock_timeout":"55P03","statement_cancelled":"57014","deadlock":"40P01","serialization":"40001","automatic_transaction_replays":0}),flush=True)
        # 20 callers, four total physical sales connections, mixed reads and
        # protected writes. Keep the same company lock domain under pool load.
        with config.transaction() as c:c.execute("SELECT set_caps('company',20,20)")
        baseline=scalar(admin,"SELECT count(*) FROM p3_security.email_outbox WHERE approval_status='awaiting_approval' AND status NOT IN ('sent','cancelled') AND review_held_at IS NULL")
        barrier=threading.Barrier(20,timeout=10)
        peak=[0,0];sample_lock=threading.Lock()
        def pressure(i):
            pool,cid=(a,"ca") if i%2==0 else (b,"ci")
            admitted=0;lat=[]
            barrier.wait()
            for j in range(30):
                t=time.perf_counter()
                if j%3:
                    with pool.transaction(read_only=True) as c:
                        assert scalar(c,"SELECT count(*) FROM events WHERE owner_user_id<>session_user::text")==0
                else:
                    with pool.transaction() as c:
                        result=scalar(c,"SELECT admit('email',%s,%s,%s)",(cid,f"pressure-{i}-{j}",f"pressure-task-{i}-{j}"))
                        assert result in ("admitted","cap")
                        admitted+=result=="admitted"
                lat.append((time.perf_counter()-t)*1000)
                with sample_lock:
                    for k,pool_ in enumerate((a,b)):peak[k]=max(peak[k],pool_.stats()["pool_size"])
            return admitted,lat
        t=time.perf_counter()
        with ThreadPoolExecutor(max_workers=20) as ex:reports=list(ex.map(pressure,range(20)))
        elapsed=time.perf_counter()-t
        accepted=sum(x[0] for x in reports);lat=sorted(v for x in reports for v in x[1])
        assert accepted==20-baseline
        assert scalar(admin,"SELECT count(*) FROM p3_security.email_outbox WHERE approval_status='awaiting_approval' AND status NOT IN ('sent','cancelled') AND review_held_at IS NULL")==20
        assert all(p<=2 for p in peak)
        import math
        print(json.dumps({"pool_pressure":{"clients":20,"operations":len(lat),"peak_sales_connections":sum(peak),
            "seconds":round(elapsed,3),"p95_ms":round(lat[math.ceil(len(lat)*.95)-1],3),
            "p99_ms":round(lat[math.ceil(len(lat)*.99)-1],3),"new_admissions":accepted,"final_pending":20,"errors":0}}),flush=True)
        # Dedicated single-connection pool to prove recycling and capacity.
        with RuntimePool(root,"p3_alice",passwords["p3_alice"],max_size=1,timeout=.3,max_waiting=1) as one:
            with one.transaction() as c:
                pid=scalar(c,"SELECT pg_backend_pid()")
                c.execute("SET application_name='fixture-dirty'")
                c.execute("SET search_path TO pg_catalog")
                c.execute("SELECT pg_advisory_lock(991827)")
                try:
                    with one.transaction():pass
                except Exception as e:assert error_kind(e)=="pool_capacity"
                else:raise AssertionError("pool capacity exceeded")
            # The pool worker resets asynchronously; wait for actual clean
            # availability, not a retry of any business transaction.
            deadline=time.monotonic()+5
            while one.stats().get("pool_available",0)<1:
                if time.monotonic()>=deadline:raise AssertionError("pool reset did not finish")
                time.sleep(.01)
            with one.transaction() as c:
                assert scalar(c,"SELECT pg_backend_pid()")==pid
                assert scalar(c,"SHOW application_name")!="fixture-dirty"
                assert scalar(c,"SHOW search_path")=="pg_catalog, p3_security, pg_temp"
                assert scalar(admin,"SELECT count(*) FROM pg_locks WHERE pid=%s AND locktype='advisory'",(pid,))==0
            try:
                with one.transaction() as c:
                    c.execute("INSERT INTO events VALUES('rollback','ca','p3_alice','rollback')")
                    raise ValueError("fixture")
            except ValueError:pass
            with one.transaction(read_only=True) as c:
                assert scalar(c,"SELECT count(*) FROM events WHERE id='rollback'")==0
            # Separate committed transaction changes visible data; snapshot stays stable.
            with one.transaction(read_only=True) as c:
                before=scalar(c,"SELECT count(*) FROM events")
                with a.transaction() as w:w.execute("INSERT INTO events VALUES('new','ca','p3_alice','new')")
                assert scalar(c,"SELECT count(*) FROM events")==before
            # Terminate the backend immediately before commit, do not replay.
            try:
                with one.transaction() as c:
                    pid=scalar(c,"SELECT pg_backend_pid()")
                    c.execute("INSERT INTO events VALUES('uncertain','ca','p3_alice','fixture')")
                    assert scalar(admin,"SELECT pg_terminate_backend(%s,5000)",(pid,))
            except OutcomeUnknown as e:assert error_kind(e)=="commit_unknown"
            else:raise AssertionError("missing unknown outcome")
            # Explicit reconciliation on a fresh transaction; no retry of insert.
            deadline=time.monotonic()+6
            while True:
                try:
                    with one.transaction(read_only=True) as c:
                        assert scalar(c,"SELECT count(*) FROM events WHERE id='uncertain'")==0
                        assert scalar(c,"SELECT pg_backend_pid()")!=pid
                    break
                except Exception as e:
                    if error_kind(e)!="pool_capacity" or time.monotonic()>=deadline:raise
            print(json.dumps({"pool_capacity_timeout":True,"same_connection_reset":True,"advisory_lock_released":True,
                "rollback_clean":True,"repeatable_read_snapshot":True,"commit_disconnect_classified_unknown":True,
                "reconciled_without_replay":True,"pool_stats":one.stats()}),flush=True)


def main():
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument("--bin",type=Path,required=True);args=ap.parse_args()
    if not __debug__:ap.error("assertions required")
    with cluster(args.bin) as root:
        with closing(PG.connect(root)) as admin:
            passwords=setup(admin)
            verify(root,admin,passwords,args.bin)


if __name__=="__main__":main()
