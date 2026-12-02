"""Bounded historical run deduplication and verified pre-image archive.

Production CLI is deliberately preview-only. No steps or business rows are
deleted. Apply is restricted to isolated test databases until the owner
decides on production backup and an audited maintenance runbook is approved.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from urllib.parse import quote

import orchestrator_log_codec as codec

MAX_BATCH = 100
PROTECTED = {"lanjing_crm.db", "luoke_crm.db"}


def _sha(raw):
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def candidates(conn, *, limit=MAX_BATCH, after_id="", through_id=None):
    cap = min(MAX_BATCH, max(1, int(limit)))
    return conn.execute(
        """SELECT id,result_json FROM worker_orchestrator_runs
           WHERE status IN ('completed','failed') AND finished_at IS NOT NULL
             AND id>? AND (CAST(? AS TEXT) IS NULL OR id<=?) ORDER BY id LIMIT ?""", (after_id, through_id, through_id, cap)).fetchall()


def plan(conn, *, limit=MAX_BATCH, after_id="", through_id=None):
    rows = candidates(conn, limit=limit, after_id=after_id, through_id=through_id)
    result = {"scanned": len(rows), "eligible": 0, "already_compact": 0,
              "invalid": 0, "before_bytes": 0, "after_bytes": 0,
              "next_after_id": rows[-1][0] if rows else after_id}
    changes = []
    for run_id, raw in rows:
        try:
            original = json.loads(raw)
            if original.get("_storage_format") == codec.FORMAT:
                codec.decode(conn, run_id, raw)
                result["already_compact"] += 1
                continue
            new = codec.encode(conn, run_id, original)
            if codec.decode(conn, run_id, new) != original:
                raise ValueError("Roundtrip mismatch")
        except (ValueError, TypeError, AttributeError, KeyError):
            result["invalid"] += 1
            continue
        a, b = len(raw.encode("utf-8")), len(new.encode("utf-8"))
        if b < a and json.loads(new).get("_storage_format") == codec.FORMAT:
            changes.append((run_id, raw, new))
            result["eligible"] += 1
            result["before_bytes"] += a
            result["after_bytes"] += b
    return result, changes


def _archive(directory, changes):
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.stat().st_mode & 0o077:
        raise PermissionError("Archive directory must be private (0700)")
    fd, name = tempfile.mkstemp(prefix="run-preimage-", suffix=".json.gz", dir=directory)
    path = Path(name)
    records = [{"id": rid, "raw": raw, "sha256": _sha(raw),
                "compact_sha256": _sha(new)} for rid, raw, new in changes]
    try:
        with os.fdopen(fd, "wb") as out:
            with gzip.GzipFile(fileobj=out, mode="wb", mtime=0) as compressed:
                compressed.write(json.dumps(records, ensure_ascii=False).encode("utf-8"))
            out.flush()
            os.fsync(out.fileno())
        with gzip.open(path, "rt", encoding="utf-8") as source:
            recovered = json.load(source)
        if recovered != records or any(_sha(r["raw"]) != r["sha256"] for r in recovered):
            raise ValueError("Archive readback mismatch")
        dirfd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def _assert_test_database(conn):
    if os.environ.get("CRM_TEST_MODE") != "1":
        raise PermissionError("Historical apply is test-only pending owner backup decision")
    temp_root = Path(tempfile.gettempdir()).resolve()
    for _, _, path in conn.execute("PRAGMA database_list"):
        if path:
            resolved = Path(path).resolve()
            if resolved.name in PROTECTED or not resolved.is_relative_to(temp_root):
                raise PermissionError("Only in-memory and temporary test databases may be changed")


def compact_test_batch(conn, archive_directory, *, limit=MAX_BATCH, after_id=""):
    _assert_test_database(conn)
    return _compact_batch(conn, archive_directory, limit=limit, after_id=after_id)


def _compact_batch(conn, archive_directory, *, limit=MAX_BATCH, after_id="", through_id=None):
    if conn.in_transaction:
        raise RuntimeError("Start outside an existing transaction")
    report, changes = plan(conn, limit=limit, after_id=after_id, through_id=through_id)
    if not changes:
        return {**report, "updated": 0}
    archive = _archive(archive_directory, changes)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for rid, old, new in changes:
            # Validate against the step rows in the write transaction.
            if codec.decode(conn, rid, new) != json.loads(old):
                raise ValueError("Step changed since archive preparation")
            cursor = conn.execute(
                """UPDATE worker_orchestrator_runs SET result_json=?
                   WHERE id=? AND result_json=? AND status IN ('completed','failed')
                     AND finished_at IS NOT NULL""", (new, rid, old))
            if cursor.rowcount != 1:
                raise RuntimeError("Run changed since archive preparation")
        conn.commit()
    except BaseException:
        conn.rollback()
        # Verified pre-image is retained for forensic recovery.
        raise
    return {**report, "updated": len(changes), "archive": str(archive)}


def main():
    parser = argparse.ArgumentParser(description="Read-only bounded run history compaction preview")
    parser.add_argument("--db", required=True)
    parser.add_argument("--limit", type=int, default=MAX_BATCH)
    parser.add_argument("--after-id", default="")
    args = parser.parse_args()
    path = Path(args.db).resolve(strict=True)
    with sqlite3.connect("file:" + quote(str(path), safe="/") + "?mode=ro",
                         uri=True, timeout=2) as conn:
        conn.execute("PRAGMA query_only=ON")
        report, _ = plan(conn, limit=args.limit, after_id=args.after_id)
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
