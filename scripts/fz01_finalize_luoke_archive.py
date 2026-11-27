#!/usr/bin/env python3
"""Finalize permanent Luoke history archive after old CRM+Email MCP are stopped.

Requires an existing FZ-00 baseline. Copies historical business and transport
SQLite using online backup, verifies SHA256/integrity, creates fail-closed lock.
Never marks old tasks done, changes customers, or sends a message.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "server"))
import legacy_archive_guard as ARCH

ARCHIVE = BASE / "backups/luoke_archive"
SOURCES = {
    "luoke_crm": BASE / "server/data/luoke_crm.db",
    "luoke_email_queue": BASE.parent / "luoke-email-mcp/outbox.db",
    "luoke_whatsapp_bridge": BASE.parent / "whatsapp-scheduler/bridge/tasks.sqlite3",
}
FINAL = {
    "luoke_crm": "luoke_crm.db",
    "luoke_email_queue": "luoke_email_queue.db",
    "luoke_whatsapp_bridge": "luoke_whatsapp_bridge.db",
}


def _hash(file: Path) -> str:
    h = hashlib.sha256()
    with file.open("rb") as f:
        for chunk in iter(lambda: f.read(1048576), b""):
            h.update(chunk)
    return h.hexdigest()


def _running_launch_agent(label: str) -> bool:
    uid = os.getuid()
    item = subprocess.run(["/bin/launchctl", "print",
        f"gui/{uid}/{label}"], capture_output=True, text=True, timeout=10)
    return item.returncode == 0


def finalize() -> dict:
    if ARCH.is_frozen():
        raise RuntimeError("Already permanently archived; never overwrite archive")
    if not list((BASE / "backups").glob("fz00_luoke_prearchive_*/manifest.json")):
        raise RuntimeError("FZ-00 verified baseline not found")
    for label in ("com.luoke.customercrm", "com.luoke.emailmcp"):
        if _running_launch_agent(label):
            raise RuntimeError(f"Old live service remains enabled: {label}")
    if ARCHIVE.exists():
        raise RuntimeError("Final archive folder already exists; refuse to overwrite")
    ARCHIVE.mkdir(mode=0o700, parents=True)
    os.chmod(ARCHIVE, 0o700)
    results = {}
    for key, source in SOURCES.items():
        if not source.is_file():
            raise RuntimeError(f"Missing input: {key}")
        target = ARCHIVE / FINAL[key]
        with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as reader:
            with sqlite3.connect(target) as writer:
                reader.backup(writer, pages=512, sleep=0.05)
                check = writer.execute("PRAGMA integrity_check").fetchone()[0]
                if check != "ok":
                    raise RuntimeError(f"Archive integrity failed: {key}")
        os.chmod(target, 0o400)
        with sqlite3.connect(target.as_uri()+"?mode=ro",uri=True) as reader:
            if key == "luoke_crm":
                count = {t:reader.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                         for t in ("customers","contacts","events","tasks","email_outbox",
                                   "email_inbound","whatsapp_outbox","quotes")}
            elif key == "luoke_email_queue":
                count = {"outbox":reader.execute("SELECT count(*) FROM outbox").fetchone()[0]}
            else:
                count = {"tasks":reader.execute("SELECT count(*) FROM tasks").fetchone()[0]}
        results[key] = {
            "path":FINAL[key], "sha256":_hash(target),
            "bytes":target.stat().st_size,"integrity_check":check,"rows":count,
        }
    report = {
        "phase":"FZ-01","created_at":datetime.now(timezone.utc).isoformat(),
        "business":"LUOKE","final_archive":True,"snapshots":results,
        "limitations":[
            "Old Whatsapp WAO-0001 cancellation was not confirmed by extension: task no longer exists.",
            "Old Whatsapp awaiting_confirmation entries stay historical and do not imply messages sent.",
        ],
    }
    manifest = ARCHIVE/"manifest.json"
    manifest.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf8")
    os.chmod(manifest,0o400)
    # Only after every database snapshot and manifest successfully pass.
    lock = ARCH.write_marker(snapshot_folder=str(ARCHIVE),actor="user_approved_business_retirement")
    assert lock["frozen"]
    return report


if __name__ == "__main__":
    report = finalize()
    print(json.dumps({"frozen":ARCH.is_frozen(),
        "archive":str(ARCHIVE),"snapshots":report["snapshots"],
        "WA_task_limitation":"WAO-0001 cancellation unverified"},ensure_ascii=False,indent=2))
