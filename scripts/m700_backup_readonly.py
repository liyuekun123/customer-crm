"""Online SQLite backup of existing CRM and Iris mail queue, source read-only.

Engineering deployment prerequisite. Does not read private content into
stdout and never alters the live SQLite connections or mail job status.
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT=Path(__file__).resolve().parents[1]
FILES=(
    ("crm", ROOT/"server"/"data"/"lanjing_crm.db"),
    ("iris_queue",ROOT/"runtime"/"iris_email_outbox.db"),
)


def main():
    stamp=datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d_%H%M%S")
    location=ROOT/"backups"/("m700_immediate_before_release_"+stamp)
    location.mkdir(mode=0o700,parents=True,exist_ok=False)
    for name,source in FILES:
        output=location/(name+"_before_release.sqlite")
        if not source.is_file() or source.is_symlink():
            raise RuntimeError("Required SQLite database missing or redirected")
        with sqlite3.connect(source.resolve().as_uri()+"?mode=ro",uri=True,timeout=30) as reader:
            reader.execute("PRAGMA query_only=ON")
            if reader.execute("PRAGMA quick_check").fetchone()[0]!="ok":
                raise RuntimeError("Live "+name+" database integrity check failed")
            with sqlite3.connect(output,timeout=30) as writer:
                reader.backup(writer,pages=1000,sleep=0.05)
        os.chmod(output,0o600)
        with sqlite3.connect(output.resolve().as_uri()+"?mode=ro",uri=True,timeout=10) as checked:
            if checked.execute("PRAGMA quick_check").fetchone()[0]!="ok":
                raise RuntimeError("Backup "+name+" integrity check failed")
        print(name,"backed_up_and_verified",output.relative_to(ROOT),output.stat().st_size)


if __name__=="__main__":
    main()
