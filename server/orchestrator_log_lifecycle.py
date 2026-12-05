"""Conservative 30/90-day lifecycle for two diagnostic-only step types.

All direct-SQL business evidence stays inline, all run/step metadata stays in
SQLite, and all original payloads remain readable. Production CLI is a
read-only report until a separate operator-approved backup/cutover enables
the archive. Never delete archived objects or automatically VACUUM.
"""
import argparse
from contextlib import closing
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
import sqlite_connection_policy as SQLITE
import tempfile
import time
from zoneinfo import ZoneInfo

import orchestrator_cold_store as cold
import orchestrator_log_codec as codec

NORMAL_DAYS = 30
EXCEPTION_DAYS = 90
BATCH = 100
MIN_BYTES = 1024
TZ = ZoneInfo("Asia/Shanghai")


def bounds(now=None):
    now = now or datetime.now(TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=TZ)
    now = now.astimezone(TZ)
    return tuple((now - timedelta(days=d)).strftime("%Y-%m-%d %H:%M:%S")
                 for d in (NORMAL_DAYS, EXCEPTION_DAYS))


# The same eligibility predicate serves preview and write-time revalidation.
_FILTER_SQLITE = """
    FROM worker_orchestrator_steps s
    JOIN worker_orchestrator_runs r ON r.id=s.run_id
    WHERE s.id>? AND s.step_name IN (?,?)
      AND s.status IN ('completed','failed','skipped')
      AND r.status IN ('completed','failed')
      AND length(r.finished_at)=19 AND datetime(r.finished_at)=r.finished_at
      AND length(s.finished_at)=19 AND datetime(s.finished_at)=s.finished_at
      AND length(CAST(s.result_json AS BLOB))>=?
      AND (CASE WHEN json_valid(s.result_json)
                THEN coalesce(json_extract(s.result_json,'$._step_storage_format'),'')
                ELSE 'invalid' END) NOT IN (?, 'invalid')
      AND ( (r.finished_at<? AND s.finished_at<?)
           OR (r.status='completed' AND coalesce(r.error,'')=''
               AND coalesce(r.stopped_after,'')='' AND s.status='completed'
               AND coalesce(s.error,'')=''
               AND NOT EXISTS(SELECT 1 FROM worker_orchestrator_steps f
                              WHERE f.run_id=r.id AND
                                (f.status='failed' OR coalesce(f.error,'')<>''))
               AND r.finished_at<? AND s.finished_at<?))
"""
_FILTER_PG = """
    FROM worker_orchestrator_steps s
    JOIN worker_orchestrator_runs r ON r.id=s.run_id
    WHERE s.id>? AND s.step_name IN (?,?)
      AND s.status IN ('completed','failed','skipped')
      AND r.status IN ('completed','failed')
      AND length(r.finished_at)=19 AND r.finished_at ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}$' AND pg_input_is_valid(r.finished_at,'timestamp')
      AND length(s.finished_at)=19 AND s.finished_at ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}$' AND pg_input_is_valid(s.finished_at,'timestamp')
      AND octet_length(COALESCE(s.result_json,''))>=?
      AND (CASE WHEN pg_input_is_valid(s.result_json,'jsonb') AND jsonb_typeof(s.result_json::jsonb)='object'
                THEN coalesce(s.result_json::jsonb->>'_step_storage_format','')
                ELSE 'invalid' END) NOT IN (?, 'invalid')
      AND ( (r.finished_at<? AND s.finished_at<?)
           OR (r.status='completed' AND coalesce(r.error,'')=''
               AND coalesce(r.stopped_after,'')='' AND s.status='completed'
               AND coalesce(s.error,'')=''
               AND NOT EXISTS(SELECT 1 FROM worker_orchestrator_steps f
                              WHERE f.run_id=r.id AND
                                (f.status='failed' OR coalesce(f.error,'')<>''))
               AND r.finished_at<? AND s.finished_at<?))
"""
_FILTER = _FILTER_SQLITE


def _filter_for(conn):
    import database_access as DB_ACCESS
    return DB_ACCESS.sql_for(conn, sqlite=_FILTER_SQLITE, pg=_FILTER_PG)


def _params(now, after_id):
    normal, exceptional = bounds(now)
    return (after_id,*sorted(cold.NAMES),MIN_BYTES,cold.FORMAT,
            exceptional,exceptional,normal,normal)


def eligible(conn, *, now=None, after_id="", limit=BATCH):
    return conn.execute(
        "SELECT s.id,s.run_id,s.step_name,s.result_json " + _filter_for(conn) +
        " ORDER BY s.id LIMIT ?", (*_params(now,after_id),max(1,min(BATCH,int(limit))))).fetchall()


def report(conn, *, now=None):
    import database_access as DB_ACCESS
    now = now or datetime.now(TZ)
    result = {"normal_hot_days":NORMAL_DAYS,"exception_hot_days":EXCEPTION_DAYS,
              "eligible":0,"stored_bytes":0,"by_step":{},"mode":"read_only",
              "source_deletion":False,"automatic_apply":False}
    size_expr = DB_ACCESS.sql_for(
        conn,
        sqlite="sum(length(CAST(s.result_json AS BLOB)))",
        pg="sum(octet_length(COALESCE(s.result_json,'')))",
    )
    for name, n, size in conn.execute(
        f"SELECT s.step_name,count(*),{size_expr} " +
        _filter_for(conn) + " GROUP BY s.step_name", _params(now,"")):
        result["eligible"] += n
        result["stored_bytes"] += int(size or 0)
        result["by_step"][name] = {"rows":n,"stored_bytes":int(size or 0)}
    result["cold_refs"] = conn.execute(
        DB_ACCESS.sql_for(
            conn,
            sqlite="""
                SELECT count(*) FROM worker_orchestrator_steps
                WHERE step_name IN (?,?) AND CASE WHEN json_valid(result_json)
                THEN json_extract(result_json,'$._step_storage_format')=? ELSE 0 END
            """,
            pg="""
                SELECT count(*) FROM worker_orchestrator_steps
                WHERE step_name IN (?,?) AND CASE WHEN pg_input_is_valid(result_json,'jsonb') AND jsonb_typeof(result_json::jsonb)='object'
                THEN (result_json::jsonb->>'_step_storage_format')=? ELSE FALSE END
            """,
        ),
        (*sorted(cold.NAMES),cold.FORMAT),
    ).fetchone()[0]
    return result


def open_preview_connection():
    # Resolve the current instance at call time; never create a DB or refresh
    # business configuration merely to compute maintenance metrics.
    from database_engine_config import selected_engine
    import database_access as DB_ACCESS
    if selected_engine() == "postgresql":
        return DB_ACCESS.open_readonly(timeout=1, rows=True)
    import db
    path=Path(db.DB_PATH).resolve(strict=True)
    db._assert_safe_db_path(str(path))
    return SQLITE.read_only(path, timeout=1)


class DailyPreview:
    """Bounded, read-only maintenance observation; never applies archival."""
    def __init__(self, *, clock=time.monotonic, interval=86400, timeout=15, retry_interval=300, max_retries=2):
        self.clock = clock
        self.interval = interval
        self.timeout = timeout
        self.next_at = 0
        self.retry_interval = retry_interval
        self.max_retries = max_retries
        self.failures = 0

    def maybe_run(self, connect):
        now = self.clock()
        if now < self.next_at:
            return None
        # Even failures cannot make this a hot-loop SQL query.
        self.next_at = now + self.interval
        try:
            with closing(connect()) as conn:
                conn.execute("PRAGMA busy_timeout=1000")
                conn.execute("PRAGMA query_only=ON")
                deadline = self.clock() + self.timeout
                has_progress = hasattr(conn, "set_progress_handler")
                if has_progress:
                    conn.set_progress_handler(lambda: int(self.clock() >= deadline), 10000)
                try:
                    result = report(conn)
                    self.failures = 0
                    return result
                finally:
                    if has_progress:
                        conn.set_progress_handler(None,0)
        except (sqlite3.Error, ValueError, OSError, RuntimeError) as exc:
            # Distinguish transient SQLite busy/interrupt from broken schema,
            # missing archive or an unexpected error. Only the former get
            # limited retries; never repeat at every worker tick indefinitely.
            code = getattr(exc,"sqlite_errorcode",0) or 0
            name = getattr(exc,"sqlite_errorname",None)
            transient = (code & 0xff) in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED,sqlite3.SQLITE_INTERRUPT)
            retry = transient and self.failures < self.max_retries
            if retry:
                self.failures += 1
                self.next_at = self.clock() + min(self.retry_interval,self.interval)
            else:
                self.failures = 0
            # No raw SQL, parameters, database paths or payloads in logs.
            return {"mode":"read_only","ok":False,"error_type":type(exc).__name__,
                    "sqlite_errorname":name,"retry_scheduled":retry}


def _assert_isolated(conn):
    # Not an enable-by-env-only gate: a production database can never be
    # supplied to this experimental writer.
    if os.environ.get("CRM_TEST_MODE") != "1":
        raise PermissionError("Cold reference apply is isolated-test only")
    path = cold.root_for(conn)
    if not path.is_relative_to(Path(tempfile.gettempdir()).resolve()):
        raise PermissionError("Only isolated temporary database allowed")
    if path.name in ("lanjing_crm.db.worker_archive", "luoke_crm.db.worker_archive"):
        raise PermissionError("Production database name prohibited")


def archive_test_batch(conn, *, now=None, after_id="", limit=BATCH):
    _assert_isolated(conn)
    if conn.in_transaction:
        raise RuntimeError("Unexpected transaction")
    now = now or datetime.now(TZ)
    rows = eligible(conn, now=now, after_id=after_id, limit=limit)
    changes = []
    original_runs = {}
    for sid,rid,name,stored in rows:
        raw = codec.decode_step(name,stored,conn=conn)
        ref = cold.put(conn,name,raw)
        if len(ref.encode()) >= len(stored.encode()):
            continue
        # Preserve all original run references, including mixed inline/ref data.
        if rid not in original_runs:
            run = conn.execute("SELECT result_json FROM worker_orchestrator_runs WHERE id=?",(rid,)).fetchone()
            original_runs[rid] = codec.decode(conn,rid,run[0])
        changes.append((sid,rid,name,stored,ref))
    if changes:
        try:
            conn.execute("BEGIN IMMEDIATE")
            # Recheck the exact candidate policy in the write transaction.
            still_eligible = {r[0]:r for r in eligible(conn,now=now,after_id=after_id,limit=limit)}
            for sid,rid,name,stored,ref in changes:
                if sid not in still_eligible or tuple(still_eligible[sid]) != (sid,rid,name,stored):
                    raise RuntimeError("Archive candidate changed")
                cur = conn.execute("UPDATE worker_orchestrator_steps SET result_json=? WHERE id=? AND result_json=?",(ref,sid,stored))
                if cur.rowcount != 1:
                    raise RuntimeError("Archive CAS conflict")
                if codec.decode_step(name,ref,conn=conn) != codec.decode_step(name,stored,conn=conn):
                    raise ValueError("Archive content changed")
            for rid,before in original_runs.items():
                run = conn.execute("SELECT result_json FROM worker_orchestrator_runs WHERE id=?",(rid,)).fetchone()
                if codec.decode(conn,rid,run[0]) != before:
                    raise ValueError("Run changed after archive")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return {"scanned":len(rows),"archived":len(changes),
            "next_after_id":rows[-1][0] if rows else after_id,"done":not rows}


def hydrate_backup(source, target):
    """Make a new snapshot standalone; source archive is read-only.

    Intended only for a fresh snapshot, not production. The snapshot may
    include cold refs created before it was taken. Archive objects are
    immutable; use their exact hashes, not current production step rows.
    """
    target_root = cold.root_for(target)
    if (cold.root_for(source) == target_root or
            target_root.name in ("lanjing_crm.db.worker_archive", "luoke_crm.db.worker_archive")):
        raise PermissionError("Cannot hydrate live database")
    if target.in_transaction:
        raise RuntimeError("Unexpected target transaction")
    if not target.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='worker_orchestrator_steps'").fetchone():
        return 0
    total, after = 0, ""
    all_names = sorted(cold.ARCHIVE_ALL_NAMES)
    placeholders = ",".join("?" for _ in all_names)
    while True:
        rows = target.execute(f"""
            SELECT id,step_name,result_json FROM worker_orchestrator_steps
            WHERE id>? AND step_name IN ({placeholders}) AND result_json IS NOT NULL
            ORDER BY id LIMIT ?
            """,(after, *all_names, BATCH)).fetchall()
        if not rows:
            break
        after = rows[-1][0]
        to_hydrate = []
        for sid, name, ref in rows:
            if cold.extract_cold_ref(name, ref, decode_step_fn=codec.decode_step):
                to_hydrate.append((sid, name, ref))
        if not to_hydrate:
            continue
        with target:
            for sid, name, ref in to_hydrate:
                raw = codec.decode_step(name, ref, conn=source, restore_cold=True)
                inline = codec.encode_step(name, raw)
                if codec.decode_step(name, inline, conn=target) != raw:
                    raise ValueError("Backup hydration failed")
                cursor = target.execute("UPDATE worker_orchestrator_steps SET result_json=? WHERE id=? AND result_json=?",(inline,sid,ref))
                if cursor.rowcount != 1:
                    raise RuntimeError("Backup hydration CAS conflict")
                total += 1
    return total


def main():
    parser=argparse.ArgumentParser(description="Read-only Worker archive lifecycle inventory")
    parser.add_argument("--db", required=True)
    parser.add_argument("--verify-cold", action="store_true", help="Verify all cold archive object checksums")
    args=parser.parse_args()
    path=Path(args.db).resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=2)) as conn:
        conn.execute("PRAGMA query_only=ON")
        if args.verify_cold:
            print(json.dumps(cold.verify_integrity(conn),ensure_ascii=False))
        else:
            print(json.dumps(report(conn),ensure_ascii=False))


if __name__=="__main__":
    main()
