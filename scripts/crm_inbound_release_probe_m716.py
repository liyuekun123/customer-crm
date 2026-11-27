"""Read-only release drain probe; prints lease and active-orchestrator counts."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path


def main() -> None:
    db_path = Path(sys.argv[1]).resolve(strict=True)
    with sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=10) as conn:
        conn.execute('PRAGMA query_only=ON')
        leases = conn.execute(
            """SELECT COUNT(*) FROM email_account_sync_leases
               WHERE lease_token IS NOT NULL AND lease_expires_at>strftime('%s','now')"""
        ).fetchone()[0]
        orchestrations = conn.execute(
            """SELECT COUNT(*) FROM worker_orchestrator_runs
               WHERE status IN ('running','processing','queued')"""
        ).fetchone()[0]
    print(f'{leases} {orchestrations}')


if __name__ == '__main__':
    main()
