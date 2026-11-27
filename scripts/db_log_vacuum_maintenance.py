#!/usr/bin/env python3
"""Operator-authorized VACUUM under the existing CRM/Hub admission barrier.

No queue edits, restarts, or file replacement. Never restores an old snapshot
over a live database. SQLite VACUUM is atomic; both services stay held while
the logical checks run. A preflight/lock failure does not force termination.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
import orchestrator_log_maintenance as MAINT
import graceful_release as RELEASE

CORE = ("customers", "contacts", "tasks", "email_outbox", "events")


def ident(value):
    return '"' + value.replace('"', '""') + '"'


def fingerprint(conn):
    schema = conn.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"
    ).fetchall()
    tables = sorted(r[1] for r in conn.execute("PRAGMA table_list")
                    if r[0] == "main" and r[2] in ("table", "virtual")
                    and not r[1].startswith("sqlite_"))
    counts = {t: conn.execute("SELECT count(*) FROM " + ident(t)).fetchone()[0] for t in tables}
    core = {}
    for t in CORE:
        if t in counts:
            h = hashlib.sha256()
            for row in conn.execute("SELECT * FROM " + ident(t) + " ORDER BY id"):
                h.update(repr(tuple(row)).encode("utf-8") + b"\n")
            core[t] = h.hexdigest()
    foreign = sorted(tuple(r) for r in conn.execute("PRAGMA foreign_key_check"))
    return {"counts": counts, "core": core,
            "schema": hashlib.sha256(repr(schema).encode()).hexdigest(),
            "foreign_keys": hashlib.sha256(repr(foreign).encode()).hexdigest(),
            "foreign_key_violations": len(foreign)}


def reclaim(conn, *, timeout=45):
    if conn.in_transaction:
        raise RuntimeError("VACUUM needs its own transaction")
    if conn.execute("SELECT count(*) FROM worker_orchestrator_runs WHERE status='running'").fetchone()[0]:
        raise RuntimeError("Active orchestrator remains; no vacuum")
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    before_pages = conn.execute("PRAGMA page_count").fetchone()[0]
    free_pages = conn.execute("PRAGMA freelist_count").fetchone()[0]
    if free_pages == 0:
        return {"before_bytes": before_pages * page_size, "after_bytes": before_pages * page_size,
                "free_pages": 0, "skipped": True}
    if mode == "wal" and conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
        raise RuntimeError("WAL checkpoint busy; no vacuum")
    before = fingerprint(conn)
    deadline = time.monotonic() + timeout
    conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
    try:
        conn.execute("VACUUM")
    finally:
        conn.set_progress_handler(None, 0)
    after = fingerprint(conn)
    if after != before:
        raise RuntimeError("Logical fingerprint changed; hold for investigation")
    if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise RuntimeError("Post-vacuum quick_check failed")
    if mode == "wal" and conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
        raise RuntimeError("Post-vacuum WAL checkpoint busy")
    return {"before_bytes": before_pages * page_size,
            "after_bytes": conn.execute("PRAGMA page_count").fetchone()[0] * page_size,
            "free_pages": free_pages, "tables_verified": len(before["counts"]),
            "core_content_verified": len(before["core"]),
            "foreign_key_violations": before["foreign_key_violations"],
            "quick_check": "ok"}


def run_held(controller, operation, *, drain_timeout=60):
    with controller.serialized():
        controller.state = {"request_id": uuid.uuid4().hex, "target": "database_vacuum",
                            "old_pids": {}, "new_pids": {}}
        started = False
        try:
            if any(RELEASE.DRAIN.holding(s, controller.root) for s in RELEASE.DRAIN.SERVICES):
                raise RELEASE.ReleaseError("Existing maintenance hold")
            for s in RELEASE.DRAIN.SERVICES:
                live = controller.probe(s)
                if live["pid"] != controller.pid(s) or not controller.health(s):
                    raise RELEASE.ReleaseError("Service preflight failed: " + s)
                controller.state["old_pids"][s] = live["pid"]
            if controller.hub_policy and not controller.hub_policy().get("ok"):
                raise RELEASE.ReleaseError("Hub policy unhealthy")
            controller.record("preflight_passed")
            deadline = controller.clock() + drain_timeout
            for s in ("crm", "hub"):
                controller.hold(s, deadline)
            controller.record("database_vacuum")
            started = True
            result = operation()
            for s in RELEASE.DRAIN.SERVICES:
                live = controller.probe(s)
                if (live["pid"] != controller.state["old_pids"][s] or not live.get("draining")
                        or not controller.health(s)):
                    raise RELEASE.ReleaseError("Final health/PID mismatch: " + s)
            if controller.hub_policy and not controller.hub_policy().get("ok"):
                raise RELEASE.ReleaseError("Hub policy unhealthy after vacuum")
            controller.release_holds()
            controller.record("completed", result=result)
            return result
        except BaseException as exc:
            # Before the database operation, release only this controller's
            # holds. After entering it, retain holds until explicit validation.
            if not started and controller.owned:
                controller.release_holds()
            controller.record("failed_held" if started else "aborted", error=str(exc)[:300])
            raise
        finally:
            for fd in controller.fds:
                os.close(fd)
            controller.fds.clear()


def wait_for_idle(read_active, *, seconds=240, clock=time.monotonic, sleep=time.sleep):
    """Wait without holding either service; only drain after a natural gap."""
    deadline=clock()+seconds
    while read_active():
        if clock()>=deadline:
            raise RuntimeError("No idle window; services were not held")
        sleep(2)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--backup", required=True)
    p.add_argument("--apply", action="store_true", required=True)
    p.add_argument("--wait-idle", type=int, default=240)
    args = p.parse_args()
    directory, _ = MAINT.verify_backup(args.backup)
    if shutil.disk_usage(MAINT.PRODUCTION.parent).free < 3 * MAINT.PRODUCTION.stat().st_size:
        raise RuntimeError("Insufficient free disk for VACUUM")
    # Do not overlap with historical compaction.
    import fcntl
    with (directory / "compaction.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        def read_active():
            from contextlib import closing
            with closing(sqlite3.connect(MAINT.PRODUCTION.as_uri()+"?mode=ro",uri=True,timeout=2)) as conn:
                return bool(conn.execute("SELECT 1 FROM worker_orchestrator_runs WHERE status='running' LIMIT 1").fetchone())
        print(json.dumps({"phase":"waiting_for_natural_idle","holds":False}),flush=True)
        wait_for_idle(read_active,seconds=max(1,min(args.wait_idle,600)))
        def operation():
            with sqlite3.connect(MAINT.PRODUCTION.as_uri() + "?mode=rw", uri=True,
                                 timeout=3) as conn:
                conn.execute("PRAGMA busy_timeout=3000")
                return reclaim(conn)
        result = run_held(RELEASE.Controller(hub_policy=RELEASE.hub_policy_health), operation,drain_timeout=30)
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
