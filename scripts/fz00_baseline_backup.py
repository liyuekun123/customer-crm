#!/usr/bin/env python3
"""FZ-00: non-destructive live SQLite snapshots and freeze-readiness audit.

Never disables or changes production services. Does not copy mailbox credentials.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHEM_ROOT = ROOT.parent
SOURCES = {
    "luoke_crm": ROOT / "server/data/luoke_crm.db",
    "luoke_email_queue": CHEM_ROOT / "luoke-email-mcp/outbox.db",
}
STATUS_TABLES = {
    "luoke_crm": (
        "customers", "contacts", "events", "tasks", "email_outbox",
        "email_inbound", "whatsapp_outbox", "whatsapp_inbound",
        "prospect_candidates", "sales_opportunities", "opportunity_samples",
        "quotes", "products", "crm_notifications", "email_sync_state",
    ),
    "luoke_email_queue": ("outbox", "daily_quota"),
}
AUDIT_STATUS = {
    "luoke_crm": ("tasks", "email_outbox", "whatsapp_outbox"),
    "luoke_email_queue": ("outbox",),
}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(2 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_only(path: Path) -> sqlite3.Connection:
    # SQLite creates no WAL, SHM, or other files in read-only mode.
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _snapshot(src: Path, target: Path) -> None:
    if not src.is_file():
        raise FileNotFoundError(src)
    with _read_only(src) as original:
        with sqlite3.connect(str(target), timeout=60) as output:
            original.backup(output, pages=1000, sleep=0.050)
            integrity = output.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise RuntimeError(f"snapshot integrity failed for {src.name}")


def _counts_and_status(path: Path, key: str) -> dict:
    result: dict = {"rows": {}, "status": {}, "integrity_check": None}
    with _read_only(path) as conn:
        result["integrity_check"] = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if result["integrity_check"] != "ok":
            raise RuntimeError(f"corrupt database {path}")
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        for table in STATUS_TABLES[key]:
            if table in tables:
                result["rows"][table] = conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
        for table in AUDIT_STATUS[key]:
            if table in tables:
                columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
                if "status" in columns:
                    result["status"][table] = [
                        {"status": str(status), "count": qty}
                        for status, qty in conn.execute(
                            f'SELECT status, count(*) FROM "{table}" GROUP BY status ORDER BY count(*) DESC'
                        )
                    ]
    return result


def _nonsecret_operational_state(out: Path) -> dict:
    state = ROOT / "server/data/crm_runtime_control.json"
    operational = {"runtime_control": None, "launch_agent_presence": {}, "notes": []}
    if state.is_file():
        # This file holds only automation pause state, never credentials.
        data = json.loads(state.read_text(encoding="utf8"))
        operational["runtime_control"] = {
            "automation_enabled": bool(data.get("automation_enabled", True)),
            "updated_at": data.get("updated_at"),
            "updated_by": data.get("updated_by"),
        }
    for label in ["com.luoke.customercrm", "com.luoke.customercrm.authgateway",
                  "com.luoke.emailmcp", "com.lanjing.mail-tunnel"]:
        candidate = Path.home() / "Library/LaunchAgents" / (label + ".plist")
        operational["launch_agent_presence"][label] = candidate.is_file()
    # An external Edge extension scheduler can still have jobs not represented
    # in the CRM SQLite: require explicit separate reconciliation.
    operational["notes"] = [
        "CRM automation pause is NOT a hard freeze; manual, sync and transport services may keep operating.",
        "Edge WhatsApp scheduler extension queue requires separate read-only observation before hard freeze.",
        "Historical CRM queue and Email MCP transport queue are independent; both must be blocked.",
        "Live CRM source may change while this non-disruptive baseline is captured.",
        "Do not confuse snapshot timestamps with a completed permanent archive.",
    ]
    return operational


def perform(out: Path) -> dict:
    if out.exists():
        raise FileExistsError(f"refuse to overwrite existing baseline {out}")
    out.mkdir(mode=0o700, parents=True)
    os.chmod(out, 0o700)
    report = {
        "phase": "FZ-00",
        "type": "pre-freeze non-disruptive baseline",
        "captured_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "production_mutation": False,
        "snapshots": {},
        "operational": {},
    }
    for key, source in SOURCES.items():
        target = out / (key + ".db")
        _snapshot(source, target)
        os.chmod(target, 0o600)
        report["snapshots"][key] = {
            "relative_file": target.name,
            "source_file_name": source.name,
            "sha256": _sha256(target),
            "size": target.stat().st_size,
            "audit": _counts_and_status(target, key),
        }
    report["operational"] = _nonsecret_operational_state(out)
    manifest = out / "manifest.json"
    manifest.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf8",
    )
    os.chmod(manifest, 0o600)
    return report


def verify(out: Path) -> bool:
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf8"))
    for key, state in manifest["snapshots"].items():
        snap = out / state["relative_file"]
        if not snap.is_file() or _sha256(snap) != state["sha256"]:
            raise RuntimeError(f"snapshot mismatch: {key}")
        if _counts_and_status(snap, key) != state["audit"]:
            raise RuntimeError(f"integrity/row count mismatch: {key}")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--verify", type=Path)
    args = parser.parse_args()
    if args.verify:
        verify(args.verify)
        print("FZ-00 VERIFIED", args.verify)
        return 0
    out = args.output or (ROOT / "backups" /
        ("fz00_luoke_prearchive_" + dt.datetime.now().strftime("%Y%m%d_%H%M%S")))
    result = perform(out)
    assert verify(out)
    print(json.dumps({
        "status": "FZ-00 baseline VERIFIED",
        "path": str(out),
        "automation_enabled_at_snapshot": result["operational"]["runtime_control"],
        "snapshots": {
            key: {
                "bytes": value["size"],
                "sha256": value["sha256"],
                "rows": value["audit"]["rows"],
                "queue_status": value["audit"]["status"],
            }
            for key, value in result["snapshots"].items()
        },
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
