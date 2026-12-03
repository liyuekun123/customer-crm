#!/usr/bin/env python3
"""Real isolated SQLite WAL -> PostgreSQL synthetic online migration."""
import argparse,json,secrets,time,sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from postgres_isolated_rehearsal import cluster,PG
from postgres_p3_approval_rehearsal import authenticate
from postgres_runtime_pool import RuntimePool
import postgres_p3_online_replication as R

def check_error(kind,fn):
    try:fn()
    except kind:return
    raise AssertionError("Expected failure did not occur")

def run(root,admin,pool,password):
    counts={}
    def passed(name):counts[name]=counts.get(name,0)+1
    def waters():
        with closing(R.source_conn(root)) as c:
            return c.execute("SELECT (SELECT COALESCE(MAX(seq),0) FROM cdc_batches),(SELECT seq FROM cdc_ack WHERE id=1)").fetchone()
    def target_water():
        with pool.transaction(read_only=True) as p:return R.state(p)[2]
    def drain():
        n=0
        while R.sync_one(root,pool) is not None:
            n+=1
            assert n<10000
        return n

    with R.business_tx(root) as c:
        c.execute("UPDATE customers SET name='snapshot visible' WHERE id='base'")
    assert waters()==(1,0);passed("capture")
    def rolled_back():
        with R.business_tx(root) as c:
            c.execute("INSERT INTO customers VALUES('rollback','none','u1')")
            c.execute("INSERT INTO events VALUES('r1','rollback',NULL,NULL,1)")
            raise ValueError("fixture rollback")
    check_error(ValueError,rolled_back)
    assert waters()==(1,0)
    with closing(R.source_conn(root)) as c:
        assert not c.execute("SELECT 1 FROM customers WHERE id='rollback'").fetchone()
        assert c.execute("SELECT count(*) FROM cdc_events").fetchone()[0]==1
    passed("capture")
    with closing(R.source_conn(root)) as c:
        check_error(sqlite3.OperationalError,lambda:c.execute("INSERT INTO customers VALUES('uncaptured','bad','u1')"))
    passed("capture")
    for sql in ("DELETE FROM cdc_events","COMMIT","PRAGMA recursive_triggers=OFF"):
        def denied():
            with R.business_tx(root) as c:c.execute(sql)
        check_error(sqlite3.DatabaseError,denied);passed("capture")
    assert waters()==(1,0)
    def during_snapshot():
        with ThreadPoolExecutor(max_workers=1) as e:
            def write():
                with R.business_tx(root) as c:
                    c.execute("UPDATE customers SET name='changed during snapshot' WHERE id='base'")
                    c.execute("INSERT INTO customers VALUES('online','new during snapshot','u2')")
                    c.execute("INSERT INTO events VALUES('online-event','online',NULL,?,?)",(b"\x01\x00",2**62))
                    c.execute("DELETE FROM customers WHERE id='delete-me'")
            e.submit(write).result(timeout=5)
    mark,initial=R.initialize(root,pool,during_snapshot=during_snapshot)
    assert mark==1 and waters()==(2,1) and target_water()==1
    with pool.transaction(read_only=True) as p:
        assert p.execute("SELECT name FROM customers WHERE id='base'").fetchone()[0]=="snapshot visible"
        assert p.execute("SELECT 1 FROM customers WHERE id='delete-me'").fetchone()
        assert not p.execute("SELECT 1 FROM customers WHERE id='online'").fetchone()
    passed("snapshot")
    check_error(R.Drift,lambda:R.initialize(root,pool));passed("snapshot")
    check_error(R.Drift,lambda:R.reconcile(root,pool));passed("snapshot")
    check_error(R.AckLost,lambda:R.sync_one(root,pool,fail_after_event=True))
    assert waters()==(2,1) and target_water()==1
    with pool.transaction(read_only=True) as p:
        assert R.manifest(p)==initial
        assert not p.execute("SELECT 1 FROM replica_batches").fetchone()
    passed("fault_recovery")
    check_error(R.AckLost,lambda:R.sync_one(root,pool,lose_ack=True))
    assert waters()==(2,1) and target_water()==2
    with RuntimePool(root,R.ROLE,password,max_size=1) as restarted:
        assert R.sync_one(root,restarted)==2 and R.sync_one(root,restarted) is None
        assert R.reconcile(root,restarted)[0]==2
    passed("fault_recovery")
    with pool.transaction(read_only=True) as p:
        assert not p.execute("SELECT 1 FROM events WHERE id='e-delete'").fetchone()
        assert not p.execute("SELECT 1 FROM email_outbox WHERE id='e-delete'").fetchone()
        assert p.execute("SELECT smtp_message_id FROM email_outbox WHERE id='historic'").fetchone()[0]=="fixture-msg"
    passed("typed_data")
    with R.business_tx(root) as c:
        c.execute("UPDATE customers SET id='renamed' WHERE id='base'")
        c.execute("UPDATE type_fixture SET k2=k2+1,raw=?,amount=?,note=? WHERE k1='中文'",(b"\x00\xfe",0.5,"中文新值"))
        c.execute("UPDATE events SET counter=?,note=? WHERE id='e1'",(2**63-1,""))
        c.execute("INSERT OR REPLACE INTO type_fixture VALUES('a',0,?,NULL,NULL)",(b"\xff",))
    assert drain()==1
    R.reconcile(root,pool);passed("typed_data")
    with pool.transaction(read_only=True) as p:
        assert p.execute("SELECT customer_id FROM events WHERE id='e1'").fetchone()[0]=="renamed"
        assert p.execute("SELECT customer_id FROM email_outbox WHERE id='historic'").fetchone()[0]=="renamed"
    passed("typed_data")
    with R.business_tx(root) as c:pass
    assert drain()==1;passed("capture")
    # Target pool actually unavailable; commits continue on SQLite.
    with RuntimePool(root,R.ROLE,password,max_size=1) as offline:pass
    with R.business_tx(root) as c:c.execute("INSERT INTO customers VALUES('offline','during unavailable mirror','u1')")
    from psycopg_pool import PoolClosed
    check_error(PoolClosed,lambda:R.sync_one(root,offline))
    assert waters()[0]>waters()[1] and drain()==1
    R.reconcile(root,pool);passed("fault_recovery")
    # An independently mutated target row must stop the stream, never overwrite.
    with pool.transaction() as p:p.execute("UPDATE customers SET name='wrong' WHERE id='renamed'")
    with R.business_tx(root) as c:c.execute("UPDATE customers SET owner='u3' WHERE id='renamed'")
    before=target_water()
    check_error(R.Drift,lambda:R.sync_one(root,pool))
    assert target_water()==before and waters()[1]==before
    with pool.transaction() as p:p.execute("UPDATE customers SET name='changed during snapshot' WHERE id='renamed'")
    assert drain()==1;R.reconcile(root,pool);passed("fault_recovery")
    # Detect a missing event in a sealed transaction; never skip it.
    with R.business_tx(root) as c:c.execute("INSERT INTO customers VALUES('seal','sealed','u1')")
    with closing(R.source_conn(root)) as c:
        c.execute("BEGIN IMMEDIATE")
        eid=c.execute("SELECT MAX(event_id) FROM cdc_events").fetchone()[0]
        saved=c.execute("SELECT * FROM cdc_events WHERE event_id=?",(eid,)).fetchone()
        c.execute("DELETE FROM cdc_events WHERE event_id=?",(eid,));c.commit()
    check_error(R.Drift,lambda:R.sync_one(root,pool))
    assert target_water()==waters()[1]
    with closing(R.source_conn(root)) as c:c.execute("INSERT INTO cdc_events VALUES(?,?,?,?,?,?)",saved)
    assert drain()==1;passed("fault_recovery")
    # Distinguish actual source schema drift from data lag.
    with closing(R.source_conn(root)) as c:
        c.execute("CREATE TABLE unexpected(x TEXT)")
    check_error(R.Drift,lambda:R.sync_one(root,pool))
    with closing(R.source_conn(root)) as c:c.execute("DROP TABLE unexpected")
    R.reconcile(root,pool);passed("fault_recovery")
    # Actual concurrent source transactions preserve serial commit order.
    start=time.monotonic()
    def writer(n):
        for i in range(20):
            with R.business_tx(root) as c:
                cid=f"concurrent-{n}-{i}"
                c.execute("INSERT INTO customers VALUES(?,?,'u1')",(cid,"concurrent"))
                c.execute("INSERT INTO events VALUES(?,?,NULL,?,?)",("event-"+cid,cid,b"\x00\xff",i))
    with ThreadPoolExecutor(max_workers=4) as ex:list(ex.map(writer,range(4)))
    writer_seconds=time.monotonic()-start
    assert waters()[0]-waters()[1]==80
    start=time.monotonic();assert drain()==80;apply_seconds=time.monotonic()-start
    high,final=R.reconcile(root,pool);passed("concurrency")
    assert final["customers"][0]==84,final
    passed("concurrency")
    # A single synchronizer drains committed transactions while new SQLite
    # transactions continue arriving. No shared process-memory event queue.
    import threading
    ready=threading.Event()
    done=threading.Event()
    def online_writer():
        ready.wait(timeout=5)
        try:
            for i in range(40):
                with R.business_tx(root) as c:
                    c.execute("INSERT INTO customers VALUES(?,?,'u1')",(f"live-{i}","live"))
                    c.execute("UPDATE type_fixture SET note=? WHERE k1='z'",(f"live {i}",))
                time.sleep(.003)
        finally:done.set()
    overlapping=0
    with ThreadPoolExecutor(max_workers=1) as ex:
        task=ex.submit(online_writer);ready.set()
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            applied=R.sync_one(root,pool)
            if applied is not None and not done.is_set():overlapping+=1
            if applied is None:
                if done.is_set():break
                time.sleep(.002)
        else:raise AssertionError("Online catchup deadline exceeded")
        task.result(timeout=5)
    assert overlapping>0 and waters()[0]==waters()[1]
    high,final=R.reconcile(root,pool)
    assert final["customers"][0]==124,final
    passed("concurrency")
    import psycopg
    for sql in ("DELETE FROM replica_batches","UPDATE replica_state SET source_id='wrong'","CREATE TABLE p3_cdc.unauthorized(x int)"):
        def denied():
            with pool.transaction() as p:p.execute(sql)
        check_error(psycopg.errors.InsufficientPrivilege,denied);passed("permissions")
    print(json.dumps({"checks":counts,"initial_rows":sum(x[0] for x in initial.values()),
        "final_rows":sum(x[0] for x in final.values()),"final_watermark":high,
        "concurrent_transactions":80,"online_transactions":40,"applied_while_writer_active":overlapping,"source_write_seconds":round(writer_seconds,3),
        "catchup_seconds":round(apply_seconds,3),"production_rows":0,"external_sends":0}),flush=True)

def main():
    ap=argparse.ArgumentParser();ap.add_argument("--bin",type=Path,required=True);a=ap.parse_args()
    if not __debug__:ap.error("Assertions required")
    with cluster(a.bin) as root,closing(PG.connect(root)) as admin:
        R.setup_source(root);password=secrets.token_urlsafe(32)
        R.setup_target(admin,password);authenticate(root,a.bin)
        with RuntimePool(root,R.ROLE,password,max_size=3,timeout=5) as pool:
            run(root,admin,pool,password)

if __name__=="__main__":main()
