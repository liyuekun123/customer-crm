#!/usr/bin/env python3
"""Synthetic core workload on real PG and SQLite. No production DB/DSN."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
os.environ["CRM_TEST_MODE"]="1"
import database_access as A
import postgres_rehearsal_adapter as PG

CAP=4
STAMP="2026-11-27 09:00:00"
JOBS=30
DDL=(
 "CREATE TABLE customers(id TEXT PRIMARY KEY,name TEXT NOT NULL,owner_user_id TEXT NOT NULL)",
 "CREATE TABLE events(id TEXT PRIMARY KEY,customer_id TEXT NOT NULL REFERENCES customers(id),owner_user_id TEXT,body TEXT)",
 "CREATE TABLE email_outbox(id TEXT PRIMARY KEY,customer_id TEXT NOT NULL REFERENCES customers(id),sales_owner_user_id TEXT,status TEXT NOT NULL,approval_status TEXT NOT NULL,created_at TEXT,review_held_at TEXT)",
 "CREATE TABLE approval_config(id INTEGER PRIMARY KEY CHECK(id=1),mode TEXT CHECK(mode IN ('company','per_account')),cap INTEGER CHECK(cap>=0))",
 "CREATE TABLE email_account_sync_leases(account_id TEXT NOT NULL,stream TEXT NOT NULL CHECK(stream IN ('replies','bounces')),folder TEXT NOT NULL,lease_token TEXT,worker_id TEXT,lease_expires_at BIGINT NOT NULL,PRIMARY KEY(account_id,stream,folder))",
 "CREATE TABLE type_fixture(id TEXT PRIMARY KEY,body TEXT,raw_json TEXT,flag INTEGER CHECK(flag IN (0,1)),epoch BIGINT,created_at TEXT)",
 "CREATE INDEX events_customer ON events(customer_id,owner_user_id)",
 "CREATE INDEX approval_owner ON email_outbox(sales_owner_user_id,approval_status,status)",
)
QUEUE_DDL="""CREATE TABLE outbox(external_id TEXT PRIMARY KEY,status TEXT NOT NULL,
 mode TEXT NOT NULL CHECK(mode IN ('scheduled','immediate')),send_at_cst TEXT NOT NULL,
 attempt_count INTEGER NOT NULL CHECK(attempt_count IN (0,1)),msgid TEXT UNIQUE NOT NULL,
 smtp_message_id TEXT,last_attempt_at TEXT,updated_at TEXT)"""
TABLES=("customers","events","email_outbox","approval_config","email_account_sync_leases","type_fixture")


def run_cmd(*args,timeout=60):
    r=subprocess.run([str(x) for x in args],capture_output=True,text=True,timeout=timeout)
    if r.returncode:raise RuntimeError(f"{Path(args[0]).name} exit {r.returncode}: {r.stderr[-2000:]}")
    return r.stdout


@contextmanager
def cluster(bin_dir):
    root=Path(tempfile.mkdtemp(prefix="crm-pg-rehearsal-",dir="/tmp")).resolve()
    try:
        (root/"socket").mkdir(mode=0o700)
        (root/"REHEARSAL_ONLY").write_text("synthetic only\n")
        run_cmd(bin_dir/"initdb","-D",root/"data","--no-locale","--encoding=UTF8","--auth=trust","-U",PG.ROLE)
        opts=f"-k {root/'socket'} -p {PG.PORT} -c listen_addresses='' -c unix_socket_permissions=0700 -c max_connections=45 -c shared_buffers=64MB"
        run_cmd(bin_dir/"pg_ctl","-D",root/"data","-l",root/"postgres.log","-o",opts,"-w","start")
        yield root
    finally:
        if (root/"data/postmaster.pid").exists():
            run_cmd(bin_dir/"pg_ctl","-D",root/"data","-m","fast","-w","stop")
        shutil.rmtree(root)
        print("isolated cluster stopped and removed",flush=True)


def sqlite_conn(path):
    c=sqlite3.connect(path,timeout=20,isolation_level=None)
    c.row_factory=sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c


@contextmanager
def tx(conn,engine):
    if engine=="pg":
        with conn.transaction():yield
    else:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def insert_rows(conn,engine,table,rows,width):
    if not rows:return
    bind=",".join(["%s" if engine=="pg" else "?"]*width)
    with closing(conn.cursor()) as cur:cur.executemany("INSERT INTO "+table+" VALUES("+bind+")",rows)


def sqlite_setup(path,n,mode):
    with closing(sqlite_conn(path)) as c:
        c.execute("PRAGMA journal_mode=WAL")
        with tx(c,"sqlite"):
            for ddl in DDL:c.execute(ddl)
            insert_rows(c,"sqlite","customers",[(f"C{i}-{j:03}",f"Fixture {i}-{j:03}",f"U{i}") for i in range(n) for j in range(60)],3)
            insert_rows(c,"sqlite","events",[(f"E{i}-{j:03}",f"C{i}-{j:03}",f"U{i}","碳氢树脂 HALS-292") for i in range(n) for j in range(60)],4)
            c.execute("INSERT INTO approval_config VALUES(1,?,?)",(mode,CAP))
            insert_rows(c,"sqlite","email_outbox",[
                ("historic-sent","C0-000","U0","sent","approved",STAMP,None),
                ("historic-held","C1-000","U1","draft","awaiting_approval",STAMP,STAMP)],7)
            insert_rows(c,"sqlite","email_account_sync_leases",[
                ("historic-account","bounces","INBOX",None,None,2**40)],6)
            insert_rows(c,"sqlite","type_fixture",[
                ("1","中文 O'Reilly ? % :x", '{"n":1,"v":null}',1,2**40,STAMP),
                ("2","",None,0,-2**40,None),("3",None,"invalid legacy JSON",None,None,"not-a-date")],6)
    for slot in (0,1):
        with closing(sqlite_conn(path.parent/f"q{slot}.db")) as c:
            c.execute("PRAGMA journal_mode=WAL")
            with tx(c,"sqlite"):
                c.execute(QUEUE_DDL)
                insert_rows(c,"sqlite","outbox",[(f"Q{slot}-{j:03}","scheduled","scheduled",STAMP,0,f"msg{slot}-{j}",None,None,None) for j in range(JOBS)],9)


def digest(rows):
    return hashlib.sha256(json.dumps([list(r) for r in rows],ensure_ascii=False,separators=(",",":")).encode()).hexdigest()


def reconcile(path,root):
    result={}
    with closing(sqlite_conn(path)) as s, closing(PG.connect(root)) as p:
        for table in TABLES:
            sql="SELECT * FROM "+table+" ORDER BY 1"+(",2,3" if table=="email_account_sync_leases" else "")
            a=s.execute(sql).fetchall();b=p.execute(sql).fetchall()
            assert len(a)==len(b) and digest(a)==digest(b),table
            result[table]=len(a)
        for slot in (0,1):
            with closing(sqlite_conn(path.parent/f"q{slot}.db")) as q:
                a=q.execute("SELECT * FROM outbox ORDER BY external_id").fetchall()
                b=p.execute(f"SELECT * FROM q{slot}.outbox ORDER BY external_id").fetchall()
                assert len(a)==len(b) and digest(a)==digest(b)
                result[f"queue_{slot}"]=len(a)
    return result


def migrate_fixture(path,root):
    with closing(sqlite_conn(path)) as s, closing(PG.connect(root)) as p:
        with tx(p,"pg"):
            for slot in (0,1):p.execute(f"DROP SCHEMA IF EXISTS q{slot} CASCADE")
            for table in reversed(TABLES):p.execute("DROP TABLE IF EXISTS "+table+" CASCADE")
            for ddl in DDL:p.execute(ddl)
            for table in TABLES:
                cur=s.execute("SELECT * FROM "+table)
                insert_rows(p,"pg",table,[tuple(r) for r in cur],len(cur.description))
            for slot in (0,1):
                p.execute(f"CREATE SCHEMA q{slot}")
                p.execute(f"SET LOCAL search_path TO q{slot},pg_catalog")
                p.execute(QUEUE_DDL)
                with closing(sqlite_conn(path.parent/f"q{slot}.db")) as q:
                    insert_rows(p,"pg","outbox",[tuple(r) for r in q.execute("SELECT * FROM outbox")],9)
                p.execute("SET LOCAL search_path TO public,pg_catalog")
                role=f"q{slot}_worker"
                if not p.execute("SELECT 1 FROM pg_roles WHERE rolname=%s",(role,)).fetchone():
                    p.execute("CREATE ROLE "+role+" NOLOGIN NOSUPERUSER")
                p.execute(f"GRANT USAGE ON SCHEMA q{slot} TO "+role)
                p.execute(f"GRANT SELECT,UPDATE ON q{slot}.outbox TO "+role)
    return reconcile(path,root)


def verify_contract(path,root):
    import psycopg
    with closing(PG.connect(root)) as p:
        row=p.execute("SELECT body,epoch FROM type_fixture WHERE id='1'").fetchone()
        assert dict(row)["body"]==row[0] and row["epoch"]==2**40
        try:
            with tx(p,"pg"):
                p.execute("INSERT INTO customers VALUES('rollback','temporary','U0')")
                p.execute("INSERT INTO customers VALUES('rollback','duplicate','U0')")
        except psycopg.errors.UniqueViolation:pass
        else:raise AssertionError("duplicate accepted")
        try:
            with tx(p,"pg"):
                p.execute("INSERT INTO email_outbox(id,customer_id,status,approval_status) VALUES('bad','missing','draft','awaiting_approval')")
        except psycopg.errors.ForeignKeyViolation:pass
        else:raise AssertionError("foreign key accepted")
        with tx(p,"pg"):
            assert PG.admit(p,"U1","C0-000","wrong",STAMP)=="wrong_owner"
        reconcile(path,root)
        try:
            with tx(p,"pg"):
                PG.bind_queue_role(p,0)
                p.execute("SELECT * FROM q1.outbox")
        except psycopg.errors.InsufficientPrivilege:pass
        else:raise AssertionError("cross-mailbox role could read other queue")
        # FTS candidate test with original CJK preprocessing, not snippet parity.
        import search as S
        samples=[("1","碳氢树脂 HALS-292"),("2","抗氧剂 AO-1010"),("3","HALS 944")]
        with closing(sqlite3.connect(":memory:")) as f:
            f.execute("CREATE VIRTUAL TABLE fts USING fts5(id UNINDEXED,body)")
            f.executemany("INSERT INTO fts VALUES(?,?)",[(i,S.fts_text(v)) for i,v in samples])
            with tx(p,"pg"):
                p.execute("CREATE TEMP TABLE fts_fixture(id text,body text) ON COMMIT DROP")
                insert_rows(p,"pg","fts_fixture",[(i,S.fts_text(v)) for i,v in samples],2)
                queries=("碳氢","292","HALS","AO-1010","944","1010","抗氧剂","HALS-292")
                expected={q:[r[0] for r in f.execute("SELECT id FROM fts WHERE fts MATCH ? ORDER BY id",(S.fts_query(q),))] for q in queries}
                baseline={q:[r[0] for r in p.execute("SELECT id FROM fts_fixture WHERE to_tsvector('simple',body) @@ plainto_tsquery('simple',%s) ORDER BY id",(S.fts_text(q),))] for q in queries}
                assert baseline["292"]!=expected["292"],"retain original mismatch evidence"
                for i,value in samples:
                    p.execute("UPDATE fts_fixture SET body=%s WHERE id=%s",(PG.fts_token_text(value),i))
                for q in queries:
                    actual=[r[0] for r in p.execute("SELECT id FROM fts_fixture WHERE to_tsvector('simple',body) @@ plainto_tsquery('simple',%s) ORDER BY id",(PG.fts_token_text(q),))]
                    assert actual==expected[q],q
                print(json.dumps({"fts_baseline_mismatches":[q for q in queries if baseline[q]!=expected[q]],
                    "fts_candidate_queries_matched":len(queries),"snippet_parity":False}),flush=True)
        # Fixture-only immediate claim: explicit ID must not be skipped.
        p.execute("INSERT INTO q0.outbox VALUES('IMMEDIATE','scheduled','immediate',%s,0,'immediate-msg',NULL,NULL,NULL)",(STAMP,))
        with closing(PG.connect(root)) as other:
            other.execute("SET lock_timeout='200ms'")
            with tx(p,"pg"):
                assert PG.queue_claim(p,0,at=STAMP,mode="immediate",email_id="IMMEDIATE")=="IMMEDIATE"
                try:
                    with tx(other,"pg"):
                        PG.queue_claim(other,0,at=STAMP,mode="immediate",email_id="IMMEDIATE")
                except psycopg.errors.LockNotAvailable:pass
                else:raise AssertionError("explicit ID incorrectly skipped locked row")
            assert other.execute("SELECT status FROM q0.outbox WHERE external_id='IMMEDIATE'").fetchone()[0]=="sending"
            with tx(other,"pg"):
                assert PG.queue_claim(other,0,at=STAMP,mode="immediate",email_id="IMMEDIATE") is None
            p.execute("DELETE FROM q0.outbox WHERE external_id='IMMEDIATE'")
        # Mode changes acquire the same lock; snapshot readers do not see
        # uncommitted writes, and a read-only repeatable read is coherent.
        with closing(PG.connect(root)) as other:
            with tx(p,"pg"):
                p.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                assert p.execute("SELECT mode FROM approval_config").fetchone()[0]=="per_account"
                with tx(other,"pg"):
                    PG.lock_approval(other)
                    other.execute("UPDATE approval_config SET mode='company' WHERE id=1")
                assert p.execute("SELECT mode FROM approval_config").fetchone()[0]=="per_account"
            assert p.execute("SELECT mode FROM approval_config").fetchone()[0]=="company"
            with tx(other,"pg"):
                PG.lock_approval(other)
                other.execute("UPDATE approval_config SET mode='per_account' WHERE id=1")
        with closing(PG.connect(root)) as other:
            with tx(p,"pg"):
                PG.lock_approval(p)
                other.execute("SET lock_timeout='200ms'")
                start=time.perf_counter()
                try:
                    with tx(other,"pg"):PG.lock_approval(other)
                except psycopg.errors.LockNotAvailable as exc:assert PG.lock_error(exc)
                else:raise AssertionError("lock timeout missing")
                waited=round((time.perf_counter()-start)*1000,2)
    def take(i):
        with closing(PG.connect(root)) as c:
            with tx(c,"pg"):
                return PG.lease(c,account="a",stream="replies",folder="INBOX",token=f"T{i}",worker=f"W{i}",expires=60,now=0)
    with ThreadPoolExecutor(max_workers=4) as pool:won=list(pool.map(take,range(4)))
    assert sum(won)==1
    with closing(PG.connect(root)) as c:
        with tx(c,"pg"):
            assert c.execute("UPDATE email_account_sync_leases SET lease_token=NULL WHERE lease_token='stale'").rowcount==0
            assert PG.lease(c,account="a",stream="replies",folder="INBOX",token="new",worker="new",expires=120,now=60)==1
            c.execute("DELETE FROM email_account_sync_leases WHERE account_id='a'")
    return {"unique_fk_and_rollback":"passed","lock_timeout_ms":waited,"lease_winners":sum(won),"stale_token_refused":True,"row_mapping":"passed","queue_cross_role_denied":True,"immediate_commit_and_no_reclaim":True,"repeatable_read_snapshot":True}


def admit_sqlite(c,owner,cid,eid):
    mode,cap=c.execute("SELECT mode,cap FROM approval_config WHERE id=1").fetchone()
    if c.execute("SELECT owner_user_id FROM customers WHERE id=?",(cid,)).fetchone()[0]!=owner:return "wrong_owner"
    if A.pending_approval_count(c,"email_outbox",owner_user_id=owner if mode=="per_account" else None)>=cap:return "cap"
    c.execute("""INSERT INTO email_outbox(id,customer_id,sales_owner_user_id,status,approval_status,created_at)
        VALUES(?,?,?,'draft','awaiting_approval',?)""",(eid,cid,owner,STAMP))
    return "admitted"


def benchmark(engine,path,root,n,mode,iterations,recycle=False):
    workers=4
    barrier=threading.Barrier(n+workers,timeout=30)
    def work(kind,i):
        with closing(PG.connect(root) if engine=="pg" else sqlite_conn(path)) as c:
            q=sqlite_conn(path.parent/f"q{i%2}.db") if engine=="sqlite" and kind=="worker" else None
            try:
                stats=Counter();lat=defaultdict(list);claims=[]
                barrier.wait()
                for j in range(iterations):
                    label="list" if kind=="employee" and j%3!=0 else "approval" if kind=="employee" or j%2==0 else "queue"
                    if recycle and kind=="employee" and j%6==0:label="hold"
                    t=time.perf_counter()
                    if label=="hold":
                        with tx(c,engine):
                            if engine=="pg":PG.lock_approval(c)
                            bind="%s" if engine=="pg" else "?"
                            stats["held"]+=c.execute("UPDATE email_outbox SET review_held_at="+bind+
                                " WHERE id=(SELECT id FROM email_outbox WHERE sales_owner_user_id="+bind+
                                " AND approval_status='awaiting_approval' AND status='draft' AND review_held_at IS NULL ORDER BY id LIMIT 1)",
                                (STAMP,f"U{i}")).rowcount
                    elif label=="list":
                        bind="%s" if engine=="pg" else "?"
                        rows=c.execute("SELECT c.id,c.owner_user_id,COUNT(e.id) FROM customers c LEFT JOIN events e ON e.customer_id=c.id AND e.owner_user_id="+bind+" GROUP BY c.id,c.owner_user_id ORDER BY c.id LIMIT 60",(f"U{i}",)).fetchall()
                        assert all(r[2]==int(r[1]==f"U{i}") for r in rows)
                    elif label=="approval":
                        owner=i if kind=="employee" else (i+j)%n
                        with tx(c,engine):
                            args=(f"U{owner}",f"C{owner}-{j%60:03}",f"{kind}-{i}-{j}")
                            result=PG.admit(c,*args,STAMP) if engine=="pg" else admit_sqlite(c,*args)
                            stats[result]+=1
                    else:
                        target=c if engine=="pg" else q
                        with tx(target,engine):
                            if engine=="pg":eid=PG.queue_claim(target,i%2,at=STAMP,mode="scheduled",email_id=None)
                            else:
                                row=A.due_queue_row(target,at=STAMP,mode="scheduled",email_id=None)
                                eid=row["external_id"] if row else None
                                if eid:assert A.claim_queue_row(target,email_id=eid,mode="scheduled",attempt_at=STAMP,updated_at=STAMP)==1
                        # A durable claim must commit before a distinct terminal
                        # transition; there is no real transport in this harness.
                        if eid:
                            with tx(target,engine):
                                bind="%s" if engine=="pg" else "?"
                                table=f"q{i%2}.outbox" if engine=="pg" else "outbox"
                                if engine=="pg":PG.bind_queue_role(target,i%2)
                                assert target.execute("UPDATE "+table+" SET status='delivery_unknown' WHERE external_id="+bind+" AND status='sending' AND attempt_count=1",(eid,)).rowcount==1
                            claims.append(eid)
                    lat[label].append((time.perf_counter()-t)*1000)
                return stats,lat,claims
            finally:
                if q:q.close()
    start=time.perf_counter()
    with ThreadPoolExecutor(max_workers=n+workers) as pool:
        fut=[pool.submit(work,k,i) for k,count in (("employee",n),("worker",workers)) for i in range(count)]
        rows=[f.result(timeout=120) for f in fut]
    elapsed=time.perf_counter()-start
    counts=Counter();lat=defaultdict(list);claims=[]
    for s,l,c in rows:
        counts.update(s);claims+=c
        for k,v in l.items():lat[k]+=v
    assert len(claims)==len(set(claims))==2*JOBS
    cap=CAP*n if mode=="per_account" else CAP
    with closing(PG.connect(root) if engine=="pg" else sqlite_conn(path)) as c:
        assert c.execute("SELECT count(*) FROM email_outbox").fetchone()[0]==counts["admitted"]+2
        pending=PG.pending_count(c) if engine=="pg" else A.pending_approval_count(c,"email_outbox")
        assert pending==counts["admitted"]-counts["held"]<=cap
        if not recycle:assert pending==cap
        else:assert counts["admitted"]>cap and counts["held"]>0
        for i in range(n):
            owner_count=PG.pending_count(c,f"U{i}") if engine=="pg" else A.pending_approval_count(c,"email_outbox",owner_user_id=f"U{i}")
            assert owner_count<=CAP
    for slot in (0,1):
        with closing(PG.connect(root) if engine=="pg" else sqlite_conn(path.parent/f"q{slot}.db")) as c:
            table=f"q{slot}.outbox" if engine=="pg" else "outbox"
            assert c.execute("SELECT count(*) FROM "+table+" WHERE status='delivery_unknown' AND attempt_count=1").fetchone()[0]==JOBS
    def pct(xs,p):return round(sorted(xs)[math.ceil(len(xs)*p)-1],3)
    return {"engine":engine,"employees":n,"workers":workers,"mode":mode,"operations":sum(map(len,lat.values())),
        "seconds":round(elapsed,3),"ops_s":round(sum(map(len,lat.values()))/elapsed,2),"counts":dict(counts),
        "unique_claims":len(claims),"recycle":recycle,"final_pending":pending,"latency_ms":{k:{"p95":pct(v,.95),"p99":pct(v,.99),"max":round(max(v),3)} for k,v in lat.items()},"invariants":"passed"}


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bin",type=Path,required=True,help="private PostgreSQL binary directory")
    ap.add_argument("--employees",type=int,choices=(2,5,10,20),nargs="+",default=[2,5,10,20])
    ap.add_argument("--iterations",type=int,default=60)
    ap.add_argument("--recycle",action="store_true")
    args=ap.parse_args()
    if not __debug__ or not 60<=args.iterations<=600:ap.error("assertions enabled; iterations 60..600")
    print("server binary:",run_cmd(args.bin/"postgres","--version").strip(),flush=True)
    with cluster(args.bin) as root:
        with closing(PG.connect(root)) as c:
            print(json.dumps({"server_version":c.execute("SHOW server_version").fetchone()[0],"tcp_listen":c.execute("SHOW listen_addresses").fetchone()[0]}),flush=True)
            from postgres_catalog_shape import verify_shape
            print(json.dumps({"catalog_shape":verify_shape(c)}),flush=True)
        for n,mode in [(x,"per_account") for x in args.employees]+([] if args.recycle else [(max(args.employees),"company")]):
            with tempfile.TemporaryDirectory(prefix="sqlite-fixture-",dir=root) as t:
                path=Path(t)/"fixture.db";sqlite_setup(path,n,mode)
                print(json.dumps({"employees":n,"mode":mode,"migration_reconciled":migrate_fixture(path,root)}),flush=True)
                if n==args.employees[0] and mode=="per_account":print(json.dumps(verify_contract(path,root)),flush=True)
                for engine in ("sqlite","pg"):
                    print(json.dumps(benchmark(engine,path,root,n,mode,args.iterations,args.recycle)),flush=True)


if __name__=="__main__":main()
