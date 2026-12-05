#!/usr/bin/env python3
"""Losslessly cold-archive historical PG17 worker_orchestrator_steps payloads.

- Moves terminal heavy step payloads older than --hot-days (default 7) into
  the instance-local content-addressed gzip archive (<DB_PATH>.worker_archive),
  replacing result_json in PG17 with a ~210-byte cold ref that preserves
  SQL-indexed metadata (discovery_run_id, inventory_fingerprint, daily_run_id,
  work_run_id).
- Verifies SHA-256 roundtrip via orchestrator_log_codec.decode_step before
  updating PG17, so worker_orchestrator_runs._step_refs checksums remain 100%
  intact.
- Optionally runs VACUUM (FULL, ANALYZE) to reclaim physical disk space.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import os
from pathlib import Path
import sys
import time
from zoneinfo import ZoneInfo

import psycopg

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

import orchestrator_cold_store as cold  # noqa: E402
import orchestrator_log_codec as codec  # noqa: E402

TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_MIGRATOR_ENV = ROOT / "runtime/pg17_prod/secrets/lanjing_pg_migrator.env"
DEFAULT_ARCHIVE_ROOT = ROOT / "server/data/lanjing_crm.db.worker_archive"


def _load_dsn(env_path: Path) -> str:
    env = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env.get("CRM_PG_DSN") or env.get("DATABASE_URL") or (
        f"host={env.get('CRM_PG_HOST', '127.0.0.1')} "
        f"port={env.get('CRM_PG_PORT', '5432')} "
        f"dbname={env.get('CRM_PG_DBNAME', 'lanjing_crm')} "
        f"user={env.get('CRM_PG_USER', 'crm_migrator')} "
        f"password={env.get('CRM_PG_PASSWORD', '')}"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Cold-archive old PG17 orchestrator step payloads.")
    parser.add_argument("--hot-days", type=int, default=3, help="Keep steps newer than N days inline in PG17 (default: 3).")
    parser.add_argument("--batch-size", type=int, default=500, help="Rows per commit batch (default: 500).")
    parser.add_argument("--vacuum-full", action="store_true", help="Run VACUUM (FULL, ANALYZE) after archiving.")
    parser.add_argument("--env-file", type=Path, default=DEFAULT_MIGRATOR_ENV)
    parser.add_argument("--archive-root", type=Path, default=DEFAULT_ARCHIVE_ROOT)
    args = parser.parse_args()

    dsn = _load_dsn(args.env_file)
    cutoff = (datetime.now(TZ) - timedelta(days=max(1, args.hot_days))).strftime("%Y-%m-%d %H:%M:%S")
    names = sorted(cold.ARCHIVE_ALL_NAMES)
    archive_root = args.archive_root.resolve()

    t0 = time.monotonic()
    scanned = 0
    archived = 0
    before_bytes = 0
    after_bytes = 0
    after_id = ""

    with psycopg.connect(dsn) as conn:
        conn.execute("SET statement_timeout = 0")
        sz_before = conn.execute("""
            SELECT pg_size_pretty(pg_total_relation_size('lanjing_crm.worker_orchestrator_steps')),
                   pg_size_pretty(pg_relation_size('lanjing_crm.worker_orchestrator_steps')),
                   pg_size_pretty(pg_total_relation_size('lanjing_crm.worker_orchestrator_steps')
                                  - pg_relation_size('lanjing_crm.worker_orchestrator_steps')
                                  - pg_indexes_size('lanjing_crm.worker_orchestrator_steps')),
                   pg_size_pretty(pg_indexes_size('lanjing_crm.worker_orchestrator_steps'))
        """).fetchone()
        print(f"BEFORE (total, heap, toast, idx): {sz_before} cutoff={cutoff}", flush=True)

        while True:
            rows = conn.execute("""
                SELECT s.id, s.step_name, s.result_json
                FROM lanjing_crm.worker_orchestrator_steps s
                JOIN lanjing_crm.worker_orchestrator_runs r ON r.id = s.run_id
                WHERE s.id > %s
                  AND s.step_name = ANY(%s)
                  AND s.status IN ('completed', 'failed', 'skipped')
                  AND r.status IN ('completed', 'failed')
                  AND r.finished_at IS NOT NULL
                  AND r.finished_at < %s
                  AND length(COALESCE(s.result_json, '')) >= 1024
                  AND strpos(COALESCE(s.result_json, ''), 'orchestrator_cold_ref_v1') = 0
                ORDER BY s.id
                LIMIT %s
            """, (after_id, names, cutoff, max(50, min(2000, args.batch_size)))).fetchall()
            if not rows:
                break
            after_id = rows[-1][0]
            scanned += len(rows)
            updates = []
            for sid, name, stored in rows:
                raw = codec.decode_step(name, stored)
                ref = cold.put(
                    conn,
                    name,
                    raw,
                    allowed_names=cold.ARCHIVE_ALL_NAMES,
                    root_override=archive_root,
                    sync_dir=False,
                )
                before_bytes += len(stored.encode("utf-8"))
                after_bytes += len(ref.encode("utf-8"))
                updates.append((ref, sid))
            if updates:
                dirfd = os.open(archive_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(dirfd)
                finally:
                    os.close(dirfd)
                with conn.cursor() as cur:
                    cur.executemany(
                        "UPDATE lanjing_crm.worker_orchestrator_steps SET result_json = %s WHERE id = %s",
                        updates,
                    )
                conn.commit()
                archived += len(updates)
            if scanned % 5000 < args.batch_size:
                print(
                    f"progress: scanned={scanned} archived={archived} "
                    f"pg_text={before_bytes/1048576:.1f}MB -> {after_bytes/1048576:.1f}MB "
                    f"({time.monotonic()-t0:.1f}s)",
                    flush=True,
                )

    print(
        f"ARCHIVE DONE: scanned={scanned} archived={archived} "
        f"pg_text={before_bytes/1048576:.1f}MB -> {after_bytes/1048576:.1f}MB "
        f"in {time.monotonic()-t0:.1f}s",
        flush=True,
    )

    if args.vacuum_full:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("SET statement_timeout = 0")
            tv = time.monotonic()
            conn.execute("VACUUM (FULL, ANALYZE) lanjing_crm.worker_orchestrator_steps")
            print(f"VACUUM FULL ANALYZE done in {time.monotonic()-tv:.1f}s", flush=True)
            sz_after = conn.execute("""
                SELECT pg_size_pretty(pg_total_relation_size('lanjing_crm.worker_orchestrator_steps')),
                       pg_size_pretty(pg_relation_size('lanjing_crm.worker_orchestrator_steps')),
                       pg_size_pretty(pg_total_relation_size('lanjing_crm.worker_orchestrator_steps')
                                      - pg_relation_size('lanjing_crm.worker_orchestrator_steps')
                                      - pg_indexes_size('lanjing_crm.worker_orchestrator_steps')),
                       pg_size_pretty(pg_indexes_size('lanjing_crm.worker_orchestrator_steps'))
            """).fetchone()
            print(f"AFTER VACUUM FULL (total, heap, toast, idx): {sz_after}", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
