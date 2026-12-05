"""Explicit, backed-up production history compaction; never called by workers."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time

import orchestrator_log_history as history
import orchestrator_log_codec as codec

ROOT = Path(__file__).resolve().parents[1]
PRODUCTION = ROOT / "server/data/lanjing_crm.db"
BACKUPS = ROOT / "runtime/production_backups"


def verify_backup(directory, *, root=BACKUPS):
    directory = Path(directory).resolve(strict=True)
    if not directory.is_relative_to(Path(root).resolve()) or directory.stat().st_mode & 0o077:
        raise PermissionError("Backup must be in the private backup directory")
    manifest = json.loads((directory / "manifest.json").read_text())
    db = directory / "lanjing_crm.db"
    if db.is_symlink() or db.stat().st_mode & 0o077:
        raise PermissionError("Backup database must be private")
    if manifest["quick_check"] != "ok" or db.stat().st_size != manifest["bytes"]:
        raise ValueError("Invalid backup manifest")
    with db.open("rb") as handle:
        if hashlib.file_digest(handle, "sha256").hexdigest() != manifest["sha256"]:
            raise ValueError("Backup checksum mismatch")
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
        cutoff = conn.execute(
            "SELECT max(id) FROM worker_orchestrator_runs WHERE status IN ('completed','failed') AND finished_at IS NOT NULL"
        ).fetchone()[0]
    if not cutoff:
        raise ValueError("No terminal run in backup")
    return directory, cutoff


def execute(conn, archive, cutoff, *, after_id="", batches=10, seconds=80):
    """Terminal rows only, no schema/step/business changes; resumable by ID."""
    if conn.in_transaction:
        raise RuntimeError("Unexpected transaction")
    result = {"scanned": 0, "eligible": 0, "updated": 0, "invalid": 0,
              "before_bytes": 0, "after_bytes": 0, "already_compact": 0,
              "next_after_id": after_id, "done": False}
    deadline = time.monotonic() + seconds
    for _ in range(max(1, min(200, batches))):
        ids = conn.execute(
            """SELECT id FROM worker_orchestrator_runs
               WHERE status IN ('completed','failed') AND finished_at IS NOT NULL
               AND id>? AND id<=? ORDER BY id LIMIT ?""",
            (result["next_after_id"], cutoff, history.MAX_BATCH)).fetchall()
        if not ids:
            result["done"] = True
            break
        for attempt in range(4):
            try:
                report = history._compact_batch(conn, archive, limit=len(ids),
                                                after_id=result["next_after_id"], through_id=cutoff)
                break
            except sqlite3.OperationalError as exc:
                # Only retry a verified lock conflict after rollback. Never
                # retry integrity, disk, archive or unknown commit failures.
                if ((getattr(exc, "sqlite_errorcode", 0) & 0xff)
                        not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                        or conn.in_transaction or attempt == 3):
                    raise
                time.sleep(min(2 ** attempt, 4))
        for k in ("scanned", "eligible", "updated", "invalid", "before_bytes",
                  "after_bytes", "already_compact"):
            result[k] += report[k]
        result["next_after_id"] = report["next_after_id"]
        print(json.dumps({"batch": report}, ensure_ascii=False), flush=True)
        if report["invalid"]:
            raise ValueError("Invalid history encountered; stop for review")
        if time.monotonic() >= deadline:
            break
    return result


def compact_snapshot_batch(conn, archive, cutoff, *, after_id="", limit=100):
    if conn.in_transaction:
        raise RuntimeError("Unexpected transaction")
    names = tuple(sorted(codec.COMPRESSIBLE_STEPS))
    placeholders = ",".join("?" for _ in names)
    rows = conn.execute(
        f"""SELECT s.id,s.step_name,s.result_json FROM worker_orchestrator_steps s
           JOIN worker_orchestrator_runs r ON r.id=s.run_id
           WHERE s.id>? AND s.run_id<=? AND s.step_name IN ({placeholders})
             AND s.status IN ('completed','failed','skipped')
             AND r.status IN ('completed','failed') AND r.finished_at IS NOT NULL
           ORDER BY s.id LIMIT ?""",
        (after_id,cutoff,*names,min(100,max(1,limit)))).fetchall()
    report = {"scanned":len(rows),"updated":0,"before_bytes":0,"after_bytes":0,
              "next_after_id":rows[-1][0] if rows else after_id,"done":not rows}
    changes = []
    for sid,name,raw in rows:
        decoded = codec.decode_step(name,raw,conn=conn)
        if decoded != raw:
            continue
        packed = codec.encode_step(name,raw)
        if packed == raw:
            continue
        if codec.decode_step(name,packed,conn=conn) != raw:
            raise ValueError("Snapshot roundtrip mismatch")
        changes.append((sid,raw,packed))
    if not changes:
        return report
    path = history._archive(archive,changes)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for sid,raw,packed in changes:
            cursor=conn.execute(
                f"""UPDATE worker_orchestrator_steps SET result_json=?
                   WHERE id=? AND result_json=? AND run_id<=?
                     AND step_name IN ({placeholders}) AND status IN ('completed','failed','skipped')
                     AND EXISTS (SELECT 1 FROM worker_orchestrator_runs r
                                 WHERE r.id=worker_orchestrator_steps.run_id
                                 AND r.status IN ('completed','failed') AND r.finished_at IS NOT NULL)""",
                (packed,sid,raw,cutoff,*names))
            if cursor.rowcount != 1:
                raise RuntimeError("Snapshot changed since archive")
            report["before_bytes"]+=len(raw.encode())
            report["after_bytes"]+=len(packed.encode())
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    report["updated"]=len(changes)
    report["archive"]=str(path)
    return report


def execute_snapshots(conn, archive, cutoff, *, after_id="", batches=200, seconds=80):
    total={"scanned":0,"updated":0,"before_bytes":0,"after_bytes":0,
           "next_after_id":after_id,"done":False}
    deadline=time.monotonic()+seconds
    for _ in range(min(200,max(1,batches))):
        for attempt in range(4):
            try:
                report=compact_snapshot_batch(conn,archive,cutoff,after_id=total["next_after_id"])
                break
            except sqlite3.OperationalError as exc:
                if ((getattr(exc,"sqlite_errorcode",0)&0xff) not in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED)
                        or conn.in_transaction or attempt==3):
                    raise
                time.sleep(min(2**attempt,4))
        for k in ("scanned","updated","before_bytes","after_bytes"):
            total[k]+=report[k]
        total["next_after_id"]=report["next_after_id"]
        total["done"]=report["done"]
        print(json.dumps({"snapshot_batch":report}),flush=True)
        if total["done"] or time.monotonic()>=deadline:
            break
    return total


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--backup", required=True)
    p.add_argument("--after-id", default="")
    p.add_argument("--kind", choices=("runs","snapshots"), default="runs")
    p.add_argument("--batches", type=int, default=10)
    p.add_argument("--apply", action="store_true", required=True)
    args = p.parse_args()
    os.umask(0o077)
    directory, cutoff = verify_backup(args.backup)
    archive = directory / ("run_preimages" if args.kind == "runs" else "step_preimages")
    with (directory / "compaction.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with sqlite3.connect(PRODUCTION.as_uri() + "?mode=rw", uri=True, timeout=3) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=3000")
            if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                raise RuntimeError("Expected WAL")
            handler = execute if args.kind == "runs" else execute_snapshots
            result = handler(conn, archive, cutoff, after_id=args.after_id,
                             batches=args.batches)
        print(json.dumps({"total": result, "backup_cutoff": cutoff}), flush=True)


if __name__ == "__main__":
    main()
