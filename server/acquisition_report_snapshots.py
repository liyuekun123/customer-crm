"""Non-authoritative acquisition read models, generated independently of UI.

Files are private local runtime data, never business mutations or Git artifacts.
One report per tick; old successful data survives failures and process restarts.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from contextlib import closing
from zoneinfo import ZoneInfo

import db
import sqlite_connection_policy as SQLITE
import release_drain as DRAIN

TZ = ZoneInfo("Asia/Shanghai")
VERSION = 1
POLL_SECONDS = 120
RETRY_SECONDS = 120
MAX_RETRY_SECONDS = 3600
# The groups are deliberately independent: no recalculation of historical
# cohorts during a live qualification refresh.
POLICIES = {
    "outcomes": ("worker", 0),
    "operational-health": ("conversion", 300),
    "qualification": ("research", 0),
    "commercial-priority": ("research", 0),
    "development-readiness": ("research", 0),
    "commercial-review": ("research", 0),
    "status": ("conversion", 1800),
    "quality-conversion": ("conversion", 1800),
    "conversion-summary": ("conversion", 1800),
    "candidate-conversion": ("conversion", 1800),
    "ai-action-routing": ("conversion", 1800),
    "held-independent-watch": ("conversion", 1800),
    "pool-research": ("conversion", 1800),
    "supply-slo": ("quality", 3600),
    "source-effectiveness": ("quality", 3600),
    "source-quality": ("quality", 3600),
    "autonomy-audit": ("quality", 3600),
    "strategy-feedback": ("quality", 3600),
    "search-novelty": ("quality", 3600),
    "independent-evidence": ("quality", 3600),
    "source-verification": ("quality", 3600),
    "buyer-supply": ("quality", 3600),
    "cohort": ("daily", 86400),
}
SHARED = frozenset(("qualification", "commercial-review", "outcomes"))
_stop = threading.Event()
_thread = None

def root_for(path):
    p = Path(path).resolve()
    inst_root = str(os.environ.get("CRM_INSTANCE_ROOT") or "").strip()
    if inst_root:
        inst = Path(inst_root).resolve()
        try:
            p.relative_to(inst / "engine")
            return inst / "data" / (p.name + ".acquisition_reports_v1")
        except ValueError:
            pass
    return p.parent / (p.name + ".acquisition_reports_v1")

def _read(root, key):
    if key not in POLICIES:
        raise ValueError("Unknown snapshot")
    try:
        with (Path(root) / (key + ".json")).open(encoding="utf-8") as f:
            value = json.load(f)
        if value.get("version") == VERSION and value.get("key") == key:
            return value
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return {}

def _write(root, key, value):
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".snapshot-", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, root / (key + ".json"))
    finally:
        if os.path.exists(name):
            os.unlink(name)

def _signals(conn):
    # Hash actual stored inputs (including same-second changes and deletes);
    # do not hash volatile audit/usage counts unrelated to qualification.
    h = hashlib.sha256()
    import database_access as DB_ACCESS
    is_pg = DB_ACCESS.db_dialect(conn) == "postgresql"
    for table in ("prospect_candidates", "prospect_evidence", "prospect_contacts",
                  "prospect_product_matches", "prospect_scores",
                  "prospect_quality_scores", "discovery_products",
                  "crm_prospect_research_snapshots", "prospect_category_fit_shadow"):
        if not DB_ACCESS.table_exists(conn, table):
            continue
        h.update(table.encode())
        if is_pg:
            # Zero-TOAST MVCC watermark: detects every INSERT, same-second
            # UPDATE (even without updated_at), and DELETE in 1 single row
            # without reading raw_text/JSON blobs or transferring full tables.
            row = conn.execute(
                "SELECT COUNT(*), "
                "COALESCE(MAX(xmin::text::bigint), 0), "
                "COALESCE(MIN(xmin::text::bigint), 0), "
                "COALESCE(SUM(pg_catalog.hashtext(ctid::text)::bigint), 0)::text "
                "FROM " + table
            ).fetchone()
            h.update(repr(tuple(row) if row is not None else ()).encode("utf-8"))
            h.update(b"\n")
        else:
            for row in conn.execute("SELECT * FROM " + table + " ORDER BY 1"):
                h.update(repr(tuple(row)).encode("utf-8"))
                h.update(b"\n")
    # Additional human decisions/category shadow evidence are audited.
    for row in conn.execute("""SELECT id,entity,entity_id,field,new_value FROM change_log
        WHERE entity LIKE 'prospect%' ORDER BY id DESC LIMIT 100"""):
        h.update(repr(tuple(row)).encode("utf-8"))
    run = conn.execute("""SELECT id,finished_at FROM worker_orchestrator_runs
        WHERE requested_by='orchestrator_background' AND finished_at IS NOT NULL
        ORDER BY finished_at DESC,id DESC LIMIT 1""").fetchone()
    return {"research": h.hexdigest(), "worker": repr(tuple(run)) if run else "none"}

def _retry_delay_seconds(old):
    try:
        failures = max(1, int(old.get("consecutive_errors") or 1))
    except (TypeError, ValueError):
        failures = 1
    return min(MAX_RETRY_SECONDS, RETRY_SECONDS * (2 ** (failures - 1)))


def _due(old, key, signals, now):
    group, seconds = POLICIES[key]
    if old.get("last_error") and now.timestamp() - old.get("attempt_epoch", 0) < _retry_delay_seconds(old):
        return False
    if "data" not in old or old.get("last_error"):
        return True
    if group == "daily":
        return old.get("business_date") != now.date().isoformat()
    if group in ("worker", "research"):
        # Midnight resets daily outcome counts even before the first run.
        return old.get("signal") != signals[group] or (
            group == "worker" and old.get("business_date") != now.date().isoformat())
    return now.timestamp() - old.get("success_epoch",0) >= seconds

def _compute(conn, key, now):
    import router_daily_acquisition as R
    if key == "outcomes":
        policy = R.DAS.get_policy(conn)
        day = now.date().isoformat()
        metrics = R.DAS._funnel_metrics(conn, day, policy)
        return {"business_date":day,"metrics":metrics,
                "scope":"daily_acquisition_controller_only"}
    if key == "operational-health":
        import automation_operational_health_service as HEALTH
        return HEALTH.snapshot(conn=conn,hours=24,now=now.replace(tzinfo=None),runtime=R.ORC.status())
    if key == "qualification":
        import qg03_development_readiness as READY
        import prospect_conversion_priorities as NEXT
        rows = [dict(r) for r in conn.execute("""SELECT * FROM prospect_candidates
            WHERE discovery_status NOT IN ('rejected','promoted_to_crm') ORDER BY id""")]
        gates = READY.batch_candidates(conn, rows)
        summary = NEXT.summarize(conn,rows,gates)
        # Shared listing is advisory only; never store promotion authority.
        return {"ids":[r["id"] for r in summary.get("human_category_review_preflight",[])],
                "counts":summary.get("counts",{}), "advisory_only":True}
    if key == "commercial-review":
        import multi_sales_shared_prospect_pipeline_m720 as PIPE
        return PIPE.commercial_review_queue(conn,"usr_alex")
    if key == "cohort":
        import acquisition_cohort_v3 as C
        return C.report(conn,start=now-dt.timedelta(days=90),end=now,as_of=now,
                        horizons=(7,30,60))
    if key == "conversion-summary":
        report=R.BUSINESS_WORKBENCH.report(conn,now=now.replace(tzinfo=None),compact=True,include_autonomy=False)
        result=dict(report.get("discovery_outreach") or {})
        result.pop("customers",None)
        return {"discovery_outreach":result}
    if key == "autonomy-audit":
        import acquisition_autonomy_audit as A
        return A.report(conn,now=now.replace(tzinfo=None),include_mature_cohort=False)
    if key == "status":
        return R.DAS.preview(conn,runtime=R.ORC.status())
    if key == "supply-slo":
        import router_acquisition_supply as S
        return S.build_supply_slo_report(conn)
    if key == "pool-research":
        import lanjing_pool_research_service as P
        return {"ok":True,**P.status(conn)}
    if key == "ai-action-routing":
        data = R.QG08.report(conn)
        queue=R.AGENT_WORK.queue_snapshot(limit=500)
        assigned=[{"candidate_id":x.get("source_ref"),
                   "company_name":x.get("company_name"),"state":x.get("state"),
                   "next_action":x.get("qg08_next_action")}
                  for x in queue.get("auto",[]) if x.get("qg08_research_only")]
        data["real_agent_research_queue"]=assigned
        data["real_research_assigned"]=len(assigned)
        return data
    funcs = {
        "source-effectiveness":R.WEEKEND.report,
        "quality-conversion":R.QUALITY_CONVERSION.calculate,
        "commercial-priority":R.QG02.report,
        "development-readiness":R.QG03.report,
        "source-quality":R.QG04.report,
        "strategy-feedback":R.QG05.report,
        "search-novelty":R.QG06.report,
        "independent-evidence":R.QG09.report,
        "source-verification":R.QG10.report,
        "buyer-supply":R.QG11.report,
        "candidate-conversion":R.QG12.report,
        "held-independent-watch":R.QG13.report,
    }
    return funcs[key](conn)

def refresh_one(path, *, root=None, now=None, compute=_compute):
    """At most one report, under a kernel-owned non-overlap lock."""
    root=Path(root or root_for(path))
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    fd=os.open(root/".writer.lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        try:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return {"skipped":"busy"}
        now=now or dt.datetime.now(TZ)
        from contextlib import nullcontext
        from database_engine_config import selected_engine
        import database_access as DB_ACCESS
        ro_ctx = nullcontext() if selected_engine() == "postgresql" else SQLITE.report_read_only()
        with ro_ctx, closing(DB_ACCESS.open_readonly(path,timeout=3,rows=True)) as conn:
            conn.execute("BEGIN" if DB_ACCESS.db_dialect(conn) != "postgresql" else "BEGIN READ ONLY")
            signals=_signals(conn)
            olds={key:_read(root,key) for key in POLICIES}
            pending=[k for k,old in olds.items() if _due(old,k,signals,now)]
            if not pending:
                return {"skipped":"current"}
            # Missing reports first; then least recently attempted so frequent
            # research updates cannot starve daily/hourly work.
            key=min(pending,key=lambda k:(0 if k=="outcomes" else 1 if "data" not in olds[k] else 2,olds[k].get("attempt_epoch",0),list(POLICIES).index(k)))
            old=olds[key]
            meta={**old,"version":VERSION,"key":key,"attempt_epoch":now.timestamp(),
                  "attempt_at":now.isoformat(timespec="seconds")}
            try:
                start=time.monotonic()
                data=compute(conn,key,now)
                if not isinstance(data,dict):
                    raise ValueError("Snapshot report must be a mapping")
                meta.update(data=data,success_epoch=now.timestamp(),
                            updated_at=now.isoformat(timespec="seconds"),
                            business_date=now.date().isoformat(),
                            signal=signals.get(POLICIES[key][0]),
                            duration_ms=round((time.monotonic()-start)*1000),
                            last_error=None,consecutive_errors=0)
                _write(root,key,meta)
                return {"key":key,"ok":True,"duration_ms":meta["duration_ms"]}
            except Exception as exc:
                # Do not replace successful content or expose raw exception
                # strings (SQL, addresses, provider configuration).
                prev_errs = int(old.get("consecutive_errors") or 0) if old.get("last_error") else 0
                failed={**old,"version":VERSION,"key":key,
                        "attempt_epoch":now.timestamp(),"attempt_at":now.isoformat(timespec="seconds"),
                        "last_error":type(exc).__name__,"consecutive_errors":prev_errs+1}
                _write(root,key,failed)
                return {"key":key,"ok":False,"error":type(exc).__name__}
    finally:
        os.close(fd)

def read_results(conn, uid, *, root, kind="diagnostics", now=None):
    """Pure cached reads. No synchronous refresh, even on first start."""
    row=conn.execute("SELECT role,status FROM crm_users WHERE id=?",(uid,)).fetchone()
    if not row or row[1]!="active" or row[0] not in ("admin","sales"):
        raise PermissionError("Active employee required")
    admin=uid=="usr_alex" and row[0]=="admin"
    if kind=="qualification":
        keys=["qualification"]
    elif kind=="outcomes":
        keys=["outcomes"]
    elif kind=="health":
        keys=["operational-health"] if admin else []
    elif kind=="diagnostics":
        keys=list(POLICIES) if admin else [k for k in POLICIES if k in SHARED]
    else:
        raise ValueError("Unknown report group")
    now=now or dt.datetime.now(TZ)
    result={}
    for key in keys:
        old=_read(root,key)
        group,seconds=POLICIES[key]
        age=max(0,now.timestamp()-old.get("success_epoch",now.timestamp()))
        stale=bool(old.get("last_error")) or (
            group=="daily" and old.get("business_date")!=now.date().isoformat()
        ) or (group=="worker" and old.get("business_date")!=now.date().isoformat()
        ) or (age>max(seconds*2,600 if key=="operational-health" else 1800))
        result[key]={"data":old.get("data"),"updated_at":old.get("updated_at"),
                     "status":"missing" if "data" not in old else "stale" if stale else "ready",
                     "last_error":old.get("last_error"),"policy":group,
                     "duration_ms":old.get("duration_ms")}
    return {"ok":True,"scope":"admin" if admin else "shared_candidate_only","reports":result}

def today_review_candidates(conn,uid,*,root):
    report=read_results(conn,uid,root=root,kind="qualification")["reports"]["qualification"]
    ids=list(dict.fromkeys(str(x) for x in (report.get("data") or {}).get("ids",[]) if x))[:25]
    rows=[]
    if ids:
        stored={r["id"]:dict(r) for r in conn.execute(
            "SELECT id,company_name,country,discovery_status FROM prospect_candidates "
            "WHERE id IN ("+",".join("?" for _ in ids)+") "
            "AND discovery_status IN ('discovered','qualified','on_hold') "
            "AND COALESCE(crm_customer_id,'')=''",ids)}
        rows=[stored[cid] for cid in ids if cid in stored]
    return {"items":rows,"count":len(rows),"status":report["status"],
            "updated_at":report["updated_at"],"advisory_only":True}


def _loop(path):
    # Read-only diagnostics never enter the business Worker execution chain.
    if _stop.wait(15):
        return
    while not _stop.is_set():
        wait_seconds = POLL_SECONDS
        try:
            outcome=DRAIN.run("crm",refresh_one,path)
            if outcome.get("key"):
                print("[acquisition-report-snapshot]",outcome,flush=True)
                dur_s = float(outcome.get("duration_ms") or 0) / 1000.0
                if dur_s >= 5.0:
                    wait_seconds = max(POLL_SECONDS, min(300, int(dur_s * 2)))
        except Exception as exc:
            print("[acquisition-report-snapshot]",type(exc).__name__,flush=True)
            wait_seconds = max(POLL_SECONDS, 180)
        if _stop.wait(wait_seconds):
            return

def start():
    global _thread
    import company_runtime_scope as COMPANY
    if db._running_test_process() or COMPANY.active_company()!="LANJING":
        return False
    if _thread and _thread.is_alive():
        return False
    _stop.clear()
    _thread=threading.Thread(target=_loop,args=(db.DB_PATH,),daemon=True,
                             name="crm-acquisition-report-snapshots")
    _thread.start()
    return True

def stop():
    _stop.set()
    if _thread and _thread.is_alive():
        _thread.join(timeout=3)
