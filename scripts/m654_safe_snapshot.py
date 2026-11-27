#!/usr/bin/env python3
"""Non-mutating online SQLite snapshots before the M6-54 code-only reload.

Copies exactly the two fixed Lanjing databases via the SQLite backup API.
Does not read credentials, send mail, pause jobs, or alter source databases.
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT=Path(__file__).resolve().parents[1]
SOURCES={
    "crm":ROOT/"server/data/lanjing_crm.db",
    "iris_queue":ROOT/"runtime/iris_email_outbox.db",
}


def main():
    stamp=datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d_%H%M%S")
    target=ROOT/"backups"/("multi_sales_m654_before_4180_reload_"+stamp)
    if target.exists():
        raise FileExistsError("Refusing to overwrite an existing snapshot")
    target.mkdir(mode=0o700)
    outcome={}
    for label,src in SOURCES.items():
        if not src.is_file() or src.is_symlink():
            raise RuntimeError("Database source missing or linked: "+label)
        dst=target/(label+".db")
        with closing(sqlite3.connect(src.resolve().as_uri()+"?mode=ro",
                                      uri=True,timeout=30)) as original:
            original.execute("PRAGMA query_only=ON")
            with closing(sqlite3.connect(dst,timeout=30)) as backup:
                original.backup(backup,pages=1000,sleep=0.05)
                backup.commit()
                if backup.execute("PRAGMA integrity_check").fetchone()[0]!="ok":
                    raise RuntimeError("Snapshot integrity check failed: "+label)
        os.chmod(dst,0o600)
        outcome[label]={"integrity":"ok","bytes":dst.stat().st_size}
    print(json.dumps({"path":str(target.relative_to(ROOT)),
                      "snapshots":outcome},sort_keys=True))


if __name__=="__main__":
    main()
