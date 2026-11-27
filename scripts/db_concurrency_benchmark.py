#!/usr/bin/env python3
"""Synthetic-only CRM concurrency benchmark. Never accepts a database path.
Uses production query, approval admission and one-use queue claim functions.
No service startup, SMTP, AI, or network; all writes confined to a fresh tempdir.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import json
import multiprocessing as mp
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import traceback

SERVER=Path(__file__).resolve().parents[1]/"server"
sys.path.insert(0,str(SERVER))
os.environ["CRM_TEST_MODE"]="1"
CAP=4
JOBS=30
STAMP="2026-11-27 09:00:00"

def prohibit_network():
    import socket
    def denied(*a,**k):raise RuntimeError("Benchmark forbids network")
    socket.socket.connect=denied
    socket.socket.connect_ex=denied
    socket.create_connection=denied
    socket.getaddrinfo=denied

def identity(i):
    import multi_sales_employee_transport_protocol as C
    return C.Identity(f"usr_bench{i}",f"mail_bench{i}",f"benchmark{i}@lanjingchemical.com","http://127.0.0.1:4193")

def queuepath(root,i):
    import multi_sales_mail_hub_m658 as H
    x=identity(i)
    return root/"mail_hub_4193"/H._slot(x.mailbox_account_id,x.sender)/"isolated_outbox.sqlite3"

def setup(root,n,mode):
    if Path(tempfile.gettempdir()).resolve() not in root.resolve().parents or not root.name.startswith("crm-concurrency-"):
        raise RuntimeError("Benchmark requires its own private temporary directory")
    os.environ["CRM_DB"]=str(root/"fixture.db")
    import db
    import account_limit_config as C
    import multi_sales_employee_queue_v2 as Q
    with closing(db.get_conn(str(root/"fixture.db"))) as c:
        db.init_db(c)
        c.execute("PRAGMA journal_mode=WAL")
        c.executemany("INSERT INTO crm_users(id,username,display_name,role,status) VALUES(?,?,?,'sales','active')",
          [(f"usr_bench{i}",f"bench{i}@example.invalid",f"Fixture {i}") for i in range(n)])
        c.executemany("INSERT INTO customers(id,name,owner_user_id,country,priority,status) VALUES(?,?,?,'Fictionland','A','准备')",
          [(f"CUS-BENCH-{i}-{j}",f"Fixture {i}-{j:03}",f"usr_bench{i}") for i in range(n) for j in range(60)])
        c.executemany("INSERT INTO events(id,customer_id,channel,direction,source,subject) VALUES(?,?,'other','in',?,?)",
          [(f"EVT-BENCH-{i}-{j}",f"CUS-BENCH-{i}-{j}",f"signed_manual_private:usr_bench{i}:fixture","Synthetic") for i in range(n) for j in range(60)])
        for i in range(2):
            x=identity(i)
            c.execute("""INSERT INTO channel_accounts(id,company_id,channel,address_normalized,verification_status,enabled)
                        VALUES(?,'LANJING','email',?,'verified',0)""",(x.mailbox_account_id,x.sender))
            c.execute("INSERT INTO user_channel_bindings(user_id,account_id,permission,is_default,active) VALUES(?,?,'owner',1,1)",
                      (x.owner_user_id,x.mailbox_account_id))
            c.execute("INSERT INTO mailbox_transport_profiles(mailbox_account_id,transport_key,status) VALUES(?,?,'ready')",
                      (x.mailbox_account_id,x.endpoint))
        c.commit()
        C.update(c,"usr_bench0",mode,{"email":CAP,"whatsapp":CAP,"procurement_daily":4,"prospect_daily":5})
    for i in range(2):
        path=queuepath(root,i);path.parent.parent.mkdir(mode=0o700,exist_ok=True);path.parent.mkdir(mode=0o700)
        Q.initialize_empty_v2(identity(i),path,synthetic=True)
        # Direct synthetic scheduled fixtures: test actual claim/finalize,
        # not signed enqueue or SMTP transport (covered by separate tests).
        with closing(sqlite3.connect(path)) as c:
            c.execute("PRAGMA journal_mode=WAL")
            for j in range(JOBS):
                eid=f"EML-BENCH-{i}-{j}"
                c.execute("""INSERT INTO outbox(external_id,account_slot,mailbox_account_id,owner_user_id,sender,
                  request_hash,mode,send_at_cst,status,msgid,to_addr,cc,subject,body,html,attachments,
                  in_reply_to,references_json,payload_json,created_at,updated_at)
                  VALUES(?,?,?,?,?,?,'scheduled',?,'scheduled',?,'fixture@example.invalid','','Synthetic',
                  'Synthetic','','[]','','[]','{}',?,?)""",
                  (eid,path.parent.name,identity(i).mailbox_account_id,identity(i).owner_user_id,identity(i).sender,
                   "a"*64,STAMP,Q._message_id(identity(i),eid),STAMP,STAMP))
            c.commit()

def child(root,n,index,kind,iterations,timeout,recycle,ready,start,out):
    prohibit_network()
    os.environ["CRM_DB"]=str(root/"fixture.db")
    import sqlite_connection_policy as P
    import sqlite_performance_monitor as M
    import approval_budget_service as B
    import multi_sales_original_api_compat as A
    import multi_sales_employee_queue_v2 as Q
    monitor=M.Monitor()
    def factory(path):
        if root not in Path(path).resolve().parents:raise RuntimeError("Outside fixture")
        def make(*a,**kw):
            c=M.ObservedConnection(*a,**kw);c.observe(monitor,"crm" if Path(path).name=="fixture.db" else "mail_queue",Path(path));return c
        return make
    M.factory_for=factory
    stats=Counter();lat=defaultdict(list);claims=[];wal_peak=0
    ready.put(1)
    if not start.wait(40):raise RuntimeError("start timeout")
    try:
        for j in range(iterations):
            label="list" if kind=="employee" and j%3!=0 else "approval" if kind=="employee" or j%2==0 else "queue"
            if recycle and kind=="employee" and j%6==0:label="hold"
            begin=time.perf_counter()
            try:
                if label=="list":
                    uid=f"usr_bench{index}"
                    with closing(P.read_only(root/"fixture.db",rows=True)) as c:
                        r=A.customers(c,uid,limit=60,offset=(j%3)*30)
                        assert r["total"]==n*60
                        for row in r["items"]:
                            assert row["n_events"]==int(row["owner_user_id"]==uid),"private event leak"
                elif label=="hold":
                    # Synthetic human review lifecycle, not a new production
                    # policy. Release only this employee's own pending slot.
                    uid=f"usr_bench{index}"
                    with closing(P.open_connection(root/"fixture.db",mode="rw",timeout=timeout,rows=True)) as c:
                        P.begin_write(c)
                        changed=c.execute("""UPDATE email_outbox SET review_held_at=?
                            WHERE id=(SELECT id FROM email_outbox
                              WHERE sales_owner_user_id=? AND approval_status='awaiting_approval'
                                AND status='draft' AND review_held_at IS NULL
                              ORDER BY id LIMIT 1)""",(STAMP,uid)).rowcount
                        c.commit()
                        stats["held"]+=changed
                elif label=="approval":
                    owner=index if kind=="employee" else (index+j)%n
                    uid=f"usr_bench{owner}";cid=f"CUS-BENCH-{owner}-{j%60}"
                    with closing(P.open_connection(root/"fixture.db",mode="rw",timeout=timeout,rows=True)) as c:
                        P.begin_write(c)
                        result=B.check(c,"email",customer_id=cid,owner_user_id=uid)
                        if result["allowed"]:
                            eid=f"EML-BENCH-{kind}-{index}-{j}"
                            c.execute("""INSERT INTO email_outbox(id,customer_id,sales_owner_user_id,to_addr,subject,body_text,
                                status,approval_status,created_at,updated_at) VALUES(?,?,?,?,?,?,'draft','awaiting_approval',?,?)""",
                                (eid,cid,uid,"fixture@example.invalid","Synthetic","Synthetic",STAMP,STAMP))
                            stats["admitted"]+=1
                        else:stats["cap_denied"]+=1
                        c.commit()
                else:
                    slot=index%2
                    x=identity(slot);path=queuepath(root,slot)
                    row=Q.claim_due(x,path,now="2035-01-01 00:00:00")
                    if row:
                        eid=row["external_id"];claims.append(eid)
                        # Explicitly synthetic ambiguous transport; no SMTP.
                        Q.finalize(x,path,eid,accepted=False)
                        stats["queue_claimed"]+=1
                    else:stats["queue_empty"]+=1
                stats[label+"_ok"]+=1
            except sqlite3.OperationalError as e:
                if P.is_lock_conflict(e):stats[label+"_lock_error"]+=1
                else:raise
            finally:
                lat[label].append((time.perf_counter()-begin)*1000)
                if j%10==0:
                    try:wal_peak=max(wal_peak,(root/"fixture.db-wal").stat().st_size)
                    except FileNotFoundError:pass
        # Drain each synthetic queue with competing workers, then verify no replay.
        if kind=="worker":
            slot=index%2;x=identity(slot);path=queuepath(root,slot)
            while True:
                row=Q.claim_due(x,path,now="2035-01-01 00:00:00")
                if not row:break
                claims.append(row["external_id"])
                Q.finalize(x,path,row["external_id"],accepted=False)
                stats["queue_claimed"]+=1
        report=monitor.collect()
        out.put({"stats":dict(stats),"lat":dict(lat),"claims":claims,"open":sum(x["open_connections"] for x in report["scopes"].values()),"gc":report["unclosed_finalized"],
            "wal_peak":wal_peak,"locks":sum(x["lock_errors"] for x in report["scopes"].values()),"tx_max_ms":max((x["transactions"]["max_ms"] for x in report["scopes"].values()),default=0)})
    except BaseException:
        out.put({"error":traceback.format_exc()})
        raise

def percentile(xs,p):
    import math
    return round(sorted(xs)[max(0,math.ceil(len(xs)*p)-1)],2)

def run(n,workers,iterations,mode,timeout=20,recycle=False):
    prohibit_network()
    with tempfile.TemporaryDirectory(prefix="crm-concurrency-synthetic-") as tmp:
        root=Path(tmp).resolve();setup(root,n,mode)
        ctx=mp.get_context("spawn")
        ready=ctx.Queue();out=ctx.Queue();start=ctx.Event()
        ps=[ctx.Process(target=child,args=(root,n,i,k,iterations,timeout,recycle,ready,start,out)) for k,count in (("employee",n),("worker",workers)) for i in range(count)]
        try:
            for p in ps:p.start()
            for p in ps:ready.get(timeout=45)
            t=time.perf_counter();start.set()
            rows=[out.get(timeout=90) for p in ps]
            elapsed=time.perf_counter()-t
            for p in ps:p.join(5)
            assert all(p.exitcode==0 for p in ps),rows
            assert all("error" not in r for r in rows),rows
            counts=Counter();times=defaultdict(list);claims=[]
            for r in rows:
                counts.update(r["stats"]);claims+=r["claims"]
                for k,v in r["lat"].items():times[k]+=v
            assert len(claims)==len(set(claims))==2*JOBS
            assert all(r["open"]==0 and r["gc"]==0 for r in rows),rows
            import approval_budget_service as B
            with closing(sqlite3.connect(root/"fixture.db")) as c:
                actual=c.execute("SELECT count(*) FROM email_outbox WHERE id LIKE 'EML-BENCH-%'").fetchone()[0]
                assert actual==counts["admitted"]
                pending=B._count(c,"email_outbox")
                assert pending==actual-counts["held"]
                assert pending<=(CAP*n if mode=="per_account" else CAP)
                if not recycle:assert pending==(CAP*n if mode=="per_account" else CAP)
                if recycle:assert actual>CAP*n and counts["held"]>0
                for i in range(n):assert B._count(c,"email_outbox",owner_user_id=f"usr_bench{i}")<=CAP
                assert c.execute("PRAGMA quick_check").fetchone()[0]=="ok"
                assert not c.execute("PRAGMA foreign_key_check").fetchall()
            for i in range(2):
                with closing(sqlite3.connect(queuepath(root,i))) as c:
                    assert c.execute("SELECT count(*) FROM outbox WHERE status='delivery_unknown' AND attempt_count=1").fetchone()[0]==JOBS
                    assert c.execute("PRAGMA quick_check").fetchone()[0]=="ok"
            result={"employees":n,"workers":workers,"mode":mode,"crm_write_timeout_s":timeout,"recycle_pending":recycle,"final_pending":pending,"elapsed_seconds":round(elapsed,2),
                "operations":sum(map(len,times.values())),"ops_per_second":round(sum(map(len,times.values()))/elapsed,2),
                "latency_ms":{k:{"count":len(v),"p50":percentile(v,.5),"p95":percentile(v,.95),"p99":percentile(v,.99),"max":round(max(v),2)} for k,v in times.items()},
                "counts":dict(counts),"lock_errors":sum(r["locks"] for r in rows),"failed_operations":sum(v for k,v in counts.items() if k.endswith("_lock_error")),
                "max_observed_transaction_ms":max(r["tx_max_ms"] for r in rows),
                "open_connections_after_work":sum(r["open"] for r in rows),"gc_unclosed":sum(r["gc"] for r in rows),
                "invariants":"passed","main_wal_sampled_peak_bytes":max(r["wal_peak"] for r in rows),"wal_bytes_after_close":sum(p.stat().st_size for p in root.rglob("*-wal"))}
            return result
        finally:
            for p in ps:
                if p.is_alive():p.terminate()
                if p.pid:p.join(2)
            ready.close();out.close()

def hold_writer(path,ready,release):
    prohibit_network()
    import sqlite_connection_policy as P
    with closing(P.open_connection(path,mode="rw",timeout=2)) as c:
        P.begin_write(c)
        c.execute("UPDATE customers SET name='uncommitted' WHERE id='CUS-BENCH-0-0'")
        ready.set()
        if not release.wait(15):raise RuntimeError("fixture hold timeout")
        c.rollback()


def race_lease(path,index,ready,start,out):
    prohibit_network()
    os.environ["CRM_DB"]=str(path)
    import sqlite_connection_policy as P
    import multi_sales_inbound_worker as W
    W.maintenance_hold_active=lambda:False # fixture only
    ready.put(1)
    if not start.wait(20):raise RuntimeError("fixture start timeout")
    token,reason=W._acquire(lambda:P.open_connection(path,mode="rw",timeout=2,rows=True),
                "usr_bench0","mail_bench0","replies","INBOX",f"fixture-{index}",60)
    out.put((token,reason))


def faults():
    prohibit_network()
    with tempfile.TemporaryDirectory(prefix="crm-concurrency-faults-") as tmp:
        root=Path(tmp).resolve();setup(root,2,"per_account");path=root/"fixture.db"
        import sqlite_connection_policy as P
        import sqlite_performance_monitor as M
        import approval_budget_service as B
        import multi_sales_inbound_worker as W
        mon=M.Monitor()
        ctx=mp.get_context("spawn");ready=ctx.Event();release=ctx.Event()
        p=ctx.Process(target=hold_writer,args=(path,ready,release))
        p.start()
        try:
            assert ready.wait(15)
            t=time.perf_counter()
            with closing(P.read_only(path)) as r:
                assert r.execute("SELECT name FROM customers WHERE id='CUS-BENCH-0-0'").fetchone()[0]!="uncommitted"
            read_ms=(time.perf_counter()-t)*1000
            with closing(sqlite3.connect(path,timeout=.2,factory=M.ObservedConnection)) as c:
                c.observe(mon,"crm",path)
                t=time.perf_counter()
                try:P.begin_write(c)
                except sqlite3.OperationalError as exc:assert P.is_lock_conflict(exc)
                else:raise AssertionError("unexpected write lock")
                wait_ms=(time.perf_counter()-t)*1000
                assert not c.in_transaction
            assert mon.collect()["scopes"]["crm"]["lock_errors"]==1
        finally:
            release.set();p.join(5)
            if p.is_alive():p.terminate();p.join()
        assert p.exitcode==0
        with closing(P.open_connection(path,mode="rw",timeout=2,rows=True)) as c:
            assert c.execute("SELECT count(*) FROM email_outbox WHERE id LIKE 'EML-BENCH-%'").fetchone()[0]==0
            assert c.execute("SELECT name FROM customers WHERE id='CUS-BENCH-0-0'").fetchone()[0]!="uncommitted"
            P.begin_write(c)
            assert B.check(c,"email",customer_id="CUS-BENCH-0-0",owner_user_id="usr_bench0")["allowed"]
            assert not B.check(c,"email",customer_id="CUS-BENCH-0-0",owner_user_id="usr_bench1")["allowed"]
            c.rollback()
        ready=ctx.Queue();out=ctx.Queue();start=ctx.Event()
        ps=[ctx.Process(target=race_lease,args=(path,i,ready,start,out)) for i in range(4)]
        try:
            for proc in ps:proc.start()
            for proc in ps:ready.get(timeout=20)
            start.set()
            pairs=[out.get(timeout=20) for proc in ps]
            for proc in ps:proc.join(5)
            assert all(proc.exitcode==0 for proc in ps)
            won=[token for token,reason in pairs if token]
            assert len(won)==1 and sum(reason=="already_running" for _,reason in pairs)==3
            cf=lambda:P.open_connection(path,mode="rw",timeout=2,rows=True)
            W._finish(cf,account="mail_bench0",stream="replies",folder="INBOX",token="stale-fixture",result={"ok":True})
            with closing(cf()) as c:
                assert c.execute("SELECT lease_token FROM email_account_sync_leases WHERE account_id='mail_bench0' AND stream='replies'").fetchone()[0]==won[0]
            W._finish(cf,account="mail_bench0",stream="replies",folder="INBOX",token=won[0],result={"ok":True})
            with closing(cf()) as c:
                assert c.execute("SELECT lease_token FROM email_account_sync_leases WHERE account_id='mail_bench0' AND stream='replies'").fetchone()[0] is None
            return {"forced_busy":1,"configured_timeout_ms":200,"observed_wait_ms":round(wait_ms,2),
                    "wal_reader_ms":round(read_ms,2),"unexpected_writes":0,"lease_contenders":4,"lease_winners":1,
                    "lease_denied":3,"stale_token_cannot_release":True,"wrong_owner_denied":True,"invariants":"passed"}
        finally:
            for proc in ps:
                if proc.is_alive():proc.terminate()
                if proc.pid:proc.join(2)
            ready.close();out.close()


if __name__=="__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--employees",type=int,choices=(2,5,10,20),default=2)
    ap.add_argument("--workers",type=int,choices=(2,4),default=4)
    ap.add_argument("--iterations",type=int,default=30)
    ap.add_argument("--mode",choices=("per_account","company"),default="per_account")
    ap.add_argument("--write-timeout",type=float,choices=(2.0,20.0),default=20.0)
    ap.add_argument("--faults",action="store_true")
    ap.add_argument("--recycle",action="store_true")
    a=ap.parse_args()
    if not __debug__:ap.error("assertions must be enabled")
    if a.recycle and a.mode!="per_account":ap.error("--recycle requires per_account mode")
    if not 12<=a.iterations<=600:ap.error("iterations must be 12..600")
    print(json.dumps(faults() if a.faults else run(a.employees,a.workers,a.iterations,a.mode,a.write_timeout,a.recycle),ensure_ascii=False),flush=True)
