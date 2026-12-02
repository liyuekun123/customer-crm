"""Bounded, process-local SQLite measurements. No SQL, bind values or record IDs.

Histograms describe observed execute/fetch calls, not complete HTTP requests.
Transaction age is from observed first in_transaction transition; a deferred
read transaction is not proof of a writer lock. Direct native sqlite handles
and cursor iteration are outside coverage. No DB changes or automatic retries.
"""
import bisect
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import stat
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import threading
import time
import weakref

BUCKETS=(0.1,0.5,1,2,5,10,20,50,100,250,500,1000,2000,5000,10000,30000,60000,120000)
SCOPES=("crm","mail_queue","mail_control")
OPS=("execute","fetch","batch","script","begin_write","commit","rollback","context_exit","close")
MIB=1024*1024
SERVER_DIR=Path(__file__).resolve().parent
SLOW_SAMPLE_MS=250
SLOW_TX_SAMPLE_MS=2000


def scope_for(path):
    p=Path(path).resolve()
    if p==Path(__file__).resolve().parent/"data"/"lanjing_crm.db":return "crm"
    if p.parent.parent.name=="mail_hub_4193":
        return {"isolated_outbox.sqlite3":"mail_queue","control.sqlite3":"mail_control"}.get(p.name)
    return None


def _empty():
    return {"n":0,"errors":0,"busy":0,"locked":0,"max_ms":0.0,"bins":[0]*(len(BUCKETS)+1)}


def _percentile(h,q):
    if not h["n"]:return None
    rank=max(1,int(h["n"]*q+0.999999))
    total=0
    for i,n in enumerate(h["bins"]):
        total+=n
        if total>=rank:return BUCKETS[i] if i<len(BUCKETS) else round(h["max_ms"],2)


def _public(h):
    return {k:v for k,v in h.items() if k!="bins"} | {
        "max_ms":round(h["max_ms"],2),"p50_upper_ms":_percentile(h,.5),
        "p95_upper_ms":_percentile(h,.95),"p99_upper_ms":_percentile(h,.99)}


class Monitor:
    def __init__(self):
        self.lock=threading.Lock()
        self.active={}
        self.paths={}
        self.metrics={}
        self.tx={}
        self.slow_sources={}
        self.closed_by_gc=0
        self.started=time.monotonic()
        self.observation_started=self.started
        self.previous={}
        self.alert_state=set()
        self.streaks={}
        self.latest=None
        self.last_sample=None
        self.last_warning={}

    def opened(self,token,scope,path):
        with self.lock:
            self.active[token]=(scope,None,None)
            # Do not collect arbitrary paths or unbounded per-account labels.
            if len(self.paths)<64:self.paths[str(path)]=scope

    def closed(self,token,gc=False):
        with self.lock:
            if self.active.pop(token,None) is not None and gc:
                self.closed_by_gc+=1

    def _record_slow(self,scope,op,source,ms):
        key=(scope,op,source)
        if key not in self.slow_sources and len(self.slow_sources)>=32:
            key=(scope,op,"other")
        row=self.slow_sources.setdefault(key,{"n":0,"max_ms":0})
        row["n"]+=1;row["max_ms"]=max(row["max_ms"],round(ms,2))

    def record(self,token,scope,op,ms,code,in_tx,stamp,source=None,tx_source=None):
        with self.lock:
            h=self.metrics.setdefault((scope,op),_empty())
            h["n"]+=1;h["max_ms"]=max(h["max_ms"],ms)
            h["bins"][bisect.bisect_left(BUCKETS,ms)]+=1
            if code is not None:
                h["errors"]+=1
                h["busy"]+=int(code==sqlite3.SQLITE_BUSY)
                h["locked"]+=int(code==sqlite3.SQLITE_LOCKED)
            if source is not None:
                self._record_slow(scope,op,source,ms)
            if token not in self.active:return
            _,start,opener=self.active[token]
            if in_tx and start is None:
                self.active[token]=(scope,stamp,tx_source or source or "other")
            elif not in_tx and start is not None:
                age=max(0,(stamp-start)*1000)
                th=self.tx.setdefault(scope,_empty())
                th["n"]+=1;th["max_ms"]=max(th["max_ms"],age)
                th["bins"][bisect.bisect_left(BUCKETS,age)]+=1
                if age>=SLOW_TX_SAMPLE_MS and opener:
                    self._record_slow(scope,"transaction",opener,age)
                self.active[token]=(scope,None,None)

    def sustained(self,code,condition):
        # Three full observation windows, not a single cold query.
        self.streaks[code]=min(3,self.streaks.get(code,0)+1) if condition else 0
        return self.streaks[code]>=3

    def collect(self):
        stamp=time.monotonic()
        with self.lock:
            metrics,self.metrics=self.metrics,{}
            tx,self.tx=self.tx,{}
            slow,self.slow_sources=self.slow_sources,{}
            paths=dict(self.paths)
            active=list(self.active.values())
            gc,self.closed_by_gc=self.closed_by_gc,0
            window=max(.001,stamp-self.started);self.started=stamp
        for s,start,opener in active:
            if start is not None and opener:
                age=max(0,(stamp-start)*1000)
                if age>=10000:
                    key=(s,"active_transaction",opener)
                    if key not in slow and len(slow)>=32:
                        key=(s,"active_transaction","other")
                    row=slow.setdefault(key,{"n":0,"max_ms":0})
                    row["n"]+=1;row["max_ms"]=max(row["max_ms"],round(age,2))
        result={"sampled_at":datetime.now(timezone.utc).isoformat(timespec="seconds"),"window_seconds":round(window,3),"pid":os.getpid(),"scopes":{},
                "unclosed_finalized":gc,"storage":{},
                "slow_sources":[{"scope":s,"operation":op,"source":source,**row}
                    for (s,op,source),row in sorted(slow.items(),key=lambda kv:-kv[1]["max_ms"])]}
        warnings=set()
        for scope in SCOPES:
            ops={op:_public(h) for (s,op),h in metrics.items() if s==scope}
            ages=[max(0,stamp-start)*1000 for s,start,_ in active if s==scope and start is not None]
            latency=[metrics[(scope,op)] for op in ("execute","fetch") if (scope,op) in metrics]
            measured=sum(h["n"] for h in latency)
            slow_count=sum(sum(h["bins"][bisect.bisect_left(BUCKETS,500)+1:]) for h in latency)
            if self.sustained(scope+":slow_burst",window>=30 and measured>=100 and slow_count*20>measured):
                warnings.add(scope+":slow_burst")
            if not ops and not ages and not any(s==scope for s,_,_ in active):continue
            busy=sum(h["busy"]+h["locked"] for h in ops.values())
            result["scopes"][scope]={"operations":ops,"transactions":_public(tx.get(scope,_empty())),
                "open_connections":sum(s==scope for s,_,_ in active),
                "active_transactions":len(ages),"oldest_transaction_ms":round(max(ages,default=0),2),
                "lock_errors":busy}
            if busy:warnings.add(scope+":lock_error")
            if max(ages,default=0)>=10000:warnings.add(scope+":long_transaction")
            if tx.get(scope,{}).get("max_ms",0)>=10000:warnings.add(scope+":long_transaction")
        for path,scope in paths.items():
            try:
                size=os.stat(path).st_size
                try:wal=os.stat(path+"-wal").st_size
                except FileNotFoundError:wal=0
                free=shutil.disk_usage(Path(path).parent).free
            except OSError:
                warnings.add(scope+":storage_unavailable");continue
            row=result["storage"].setdefault(scope,{"files":0,"db_bytes":0,"wal_bytes":0,"free_bytes_min":free,"growth_bytes":0})
            row["files"]+=1;row["db_bytes"]+=size;row["wal_bytes"]+=wal
            row["free_bytes_min"]=min(row["free_bytes_min"],free)
            prior=self.previous.get(path)
            if prior is not None:row["growth_bytes"]+=size-prior
            self.previous[path]=size
            if wal>=128*MIB:warnings.add(scope+":large_wal")
            if free<2*1024*MIB:warnings.add(scope+":low_disk")
        for scope in SCOPES:
            row=result["storage"].get(scope)
            if row is not None:
                row["growth_bytes_per_minute"]=round(row["growth_bytes"]*60/window)
            if self.sustained(scope+":rapid_growth",window>=30 and row is not None
                              and row["growth_bytes_per_minute"]>=16*MIB):
                warnings.add(scope+":rapid_growth")
        result["warnings"]=sorted(warnings)
        result["opened_warnings"]=sorted(warnings-self.alert_state)
        result["cleared_warnings"]=sorted(self.alert_state-warnings)
        self.alert_state=warnings
        with self.lock:
            self.latest=result
            self.last_sample=stamp
            for code in warnings:self.last_warning[code]=stamp
            self.last_warning={k:v for k,v in self.last_warning.items() if stamp-v<=900}
        return result

    def recent_warnings(self):
        # A transient lock error must not vanish before the next worker
        # notification sweep. Missing/stale telemetry is not recovery proof.
        now=time.monotonic()
        with self.lock:
            if self.last_sample is None or now-self.last_sample>180:return None
            if not self.latest or ("crm" not in self.latest["scopes"] and
                                   "crm" not in self.latest["storage"]):return None
            return sorted(k for k,v in self.last_warning.items() if now-v<=600)


MONITOR=Monitor()
_ENABLED=False
_STOP=None
_THREAD=None


def _local_handler(path,role,*,max_bytes=2*MIB,backups=3):
    # Separate fixed file per single-process production service. A private
    # directory protects even rotated files; never follow an injected symlink.
    if role not in ("crm","hub"):raise ValueError("unknown service")
    folder=Path(path).resolve().parent/"sqlite_performance"
    folder.mkdir(mode=0o700,exist_ok=True)
    st=folder.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)&0o077:
        raise PermissionError("metrics directory must be private")
    file=folder/(role+".log")
    for candidate in [file,*[Path(str(file)+"."+str(i)) for i in range(1,backups+1)]]:
        try:st=candidate.lstat()
        except FileNotFoundError:continue
        if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid():
            raise PermissionError("unsafe metrics log")
    return RotatingFileHandler(file,maxBytes=max_bytes,backupCount=backups,encoding="utf-8")


def start_reporter(path,*,interval=60,role="crm"):
    """Only production service startup, never ordinary imports/tests."""
    global _ENABLED,_STOP,_THREAD
    import db
    if db._running_test_process() or scope_for(path)!="crm" or os.getenv("CRM_DB_METRICS","1")=="0":return False
    if _THREAD is not None and _THREAD.is_alive():return True
    try:handler=_local_handler(path,role)
    except Exception:
        print("[sqlite-performance] reporter_storage_unavailable",flush=True)
        return False
    _ENABLED=True
    MONITOR.started=time.monotonic()
    MONITOR.observation_started=MONITOR.started
    _STOP=threading.Event()
    stop=_STOP
    def loop():
        try:
            while not stop.wait(interval):
                try:
                    row=MONITOR.collect()
                    message="[sqlite-performance] "+json.dumps(row,separators=(",",":"))
                    handler.handle(logging.LogRecord("sqlite-performance",logging.INFO,"",0,message,(),None))
                except Exception:
                    # Observability is never allowed to stop business processing.
                    print("[sqlite-performance] reporter_error",flush=True)
        finally:
            handler.close()
    _THREAD=threading.Thread(target=loop,name="sqlite-performance",daemon=True)
    try:_THREAD.start()
    except Exception:
        _ENABLED=False
        handler.close()
        return False
    return True


def stop_reporter():
    global _ENABLED
    _ENABLED=False
    if _STOP is not None:_STOP.set()
    if _THREAD is not None:_THREAD.join(timeout=1)


def factory_for(path):
    if not _ENABLED:return sqlite3.Connection
    try:scope=scope_for(path)
    except (OSError,ValueError):return sqlite3.Connection
    if scope is None:return sqlite3.Connection
    def create(*args,**kwargs):
        c=ObservedConnection(*args,**kwargs)
        try:c.observe(MONITOR,scope,Path(path).resolve())
        except Exception:pass
        return c
    return create


def _slow_source():
    # Inspect only static Python source metadata on slow calls. No locals,
    # SQL text, arguments, full paths, stack dump or dynamic function labels.
    frame=sys._getframe(1)
    try:
        for _ in range(16):
            if frame is None:break
            name=Path(frame.f_code.co_filename)
            if (name.parent==SERVER_DIR and name.name not in
                ("sqlite_performance_monitor.py","sqlite_connection_policy.py")):
                return name.name+":"+str(frame.f_lineno)
            frame=frame.f_back
        return "other"
    finally:
        del frame


class ObservedCursor(sqlite3.Cursor):
    def execute(self,sql,parameters=()):
        op="begin_write" if isinstance(sql,str) and sql.lstrip()[:32].upper().startswith("BEGIN IMMEDIATE") else "execute"
        return self.connection.measure(op,lambda:super(ObservedCursor,self).execute(sql,parameters))

    def executemany(self,sql,parameters):
        return self.connection.measure("batch",lambda:super(ObservedCursor,self).executemany(sql,parameters))

    def executescript(self,sql_script):
        return self.connection.measure("script",lambda:super(ObservedCursor,self).executescript(sql_script))

    def fetchone(self):
        return self.connection.measure("fetch",super().fetchone)

    def fetchall(self):
        return self.connection.measure("fetch",super().fetchall)

    def fetchmany(self,*args,**kwargs):
        return self.connection.measure("fetch",lambda:super(ObservedCursor,self).fetchmany(*args,**kwargs))


class ObservedConnection(sqlite3.Connection):
    def observe(self,monitor,scope,path):
        self._monitor=monitor;self._scope=scope;self._token=object();self._tx_active=False
        monitor.opened(self._token,scope,path)
        self._finalizer=weakref.finalize(self,monitor.closed,self._token,True)

    def measure(self,op,fn):
        start=time.monotonic();code=None
        was_in_tx=getattr(self,"_tx_active",False)
        try:return fn()
        except BaseException as exc:
            raw=getattr(exc,"sqlite_errorcode",0)
            code=(raw&255) if isinstance(raw,int) else 0
            raise
        finally:
            try:
                stamp=time.monotonic()
                try:in_tx=self.in_transaction
                except sqlite3.Error:in_tx=False
                self._tx_active=bool(in_tx)
                ms=(stamp-start)*1000
                source=_slow_source() if ms>=SLOW_SAMPLE_MS else None
                tx_source=(source or _slow_source()) if (in_tx and not was_in_tx) else None
                self._monitor.record(self._token,self._scope,op,ms,code,in_tx,stamp,source,tx_source=tx_source)
            except Exception:
                pass

    def cursor(self,factory=ObservedCursor):
        return super().cursor(factory)

    def execute(self,sql,parameters=()):
        return self.cursor().execute(sql,parameters)

    def executemany(self,sql,parameters):
        return self.cursor().executemany(sql,parameters)

    def executescript(self,sql_script):
        return self.cursor().executescript(sql_script)

    def commit(self):
        return self.measure("commit",super().commit)

    def rollback(self):
        return self.measure("rollback",super().rollback)

    def __exit__(self,*args):
        return self.measure("context_exit",lambda:super(ObservedConnection,self).__exit__(*args))

    def close(self):
        result=self.measure("close",super().close)
        try:
            self._monitor.closed(self._token)
            self._finalizer.detach()
        except Exception:
            pass
        return result

def reconcile_notifications(conn,monitor=MONITOR):
    """Called only from the existing CRM notification sweep.

    One administrator-visible notice per scope/reason, no raw statements,
    parameters or automatic remediation. Do not resolve on missing metrics.
    """
    recent=monitor.recent_warnings()
    if recent is None:return {"observed":False,"opened":0,"resolved":0}
    import notification_service as NS
    opened=resolved=0
    descriptions={
        "lock_error":"观察到 SQLite BUSY/LOCKED 错误",
        "long_transaction":"观察到持续至少10秒的事务（可能为读事务）",
        "large_wal":"WAL 文件达到128 MiB",
        "low_disk":"可用磁盘空间不足2 GiB",
        "storage_unavailable":"数据库文件容量采样失败",
        "slow_burst":"连续3个采样窗口超过5%的查询操作耗时大于500毫秒（每窗至少100次）",
        "rapid_growth":"连续3个采样窗口主库文件增长速率达到16 MiB/分钟",
    }
    # The Hub reporter lives in another process. Never resolve its alarms
    # based on a CRM-only observation. Its warnings are currently log-only.
    scope="crm"
    recovery_window=monitor.last_sample-monitor.observation_started>=600
    for reason,description in descriptions.items():
        code=scope+":"+reason
        key="sqlite-performance:"+code
        row=conn.execute("SELECT is_resolved FROM crm_notifications WHERE dedupe_key=?",(key,)).fetchone()
        if code in recent:
            if row is None or row[0]:
                NS.upsert_notification(conn,dedupe_key=key,
                    kind="database_performance_attention",severity="warning",
                    title="数据库性能异常",body=scope+"： "+description+"。请查看聚合监控；系统未自动重试或修改业务状态。")
                opened+=1
        elif recovery_window and row is not None and not row[0]:
            resolved+=bool(NS.resolve_notification(conn,key))
    return {"observed":True,"opened":opened,"resolved":resolved}
