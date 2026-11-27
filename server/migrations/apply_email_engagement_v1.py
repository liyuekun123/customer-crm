"""One-purpose, owner-approved Lanjing email-engagement schema migration.

Default action is read-only inspection. --apply requires the explicit owner
no-backup choice recorded on 2026-11-17. Never calls the broad migrate.py
or init_db(), and never changes existing business rows.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import sqlite3
import sys

SERVER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVER))
import db  # noqa: E402

MIGRATION = Path(__file__).with_name("20261117_email_engagement_v1.sql")
TARGET = Path(db.LANJING_PRODUCTION_DB_PATH).resolve()
TABLES = (
    "email_engagement_permissions",
    "email_engagement_manifests",
    "email_engagement_links",
    "email_engagement_tokens",
    "email_engagement_observations",
    "email_engagement_rollups",
)
BUSINESS_TABLES = ("customers", "contacts", "email_outbox", "events")
REQUIRED = {
    "email_engagement_permissions": {"contact_id", "allowed", "legal_basis", "evidence_ref"},
    "email_engagement_manifests": {"email_id", "rendered_hash", "contact_id"},
    "email_engagement_links": {"link_id", "destination_url", "email_id"},
    "email_engagement_tokens": {"token_hash", "kind", "email_id"},
    "email_engagement_observations": {"event_id", "dedup_key", "observed_at_utc"},
    "email_engagement_rollups": {"email_id", "unique_open_windows", "unique_clicked_links"},
}


def _connect():
    if not TARGET.is_file() or TARGET != (SERVER / "data" / "lanjing_crm.db").resolve():
        raise RuntimeError("The exact formal Lanjing DB path was not verified")
    conn = sqlite3.connect(TARGET.as_uri() + "?mode=rw", uri=True, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def _business_counts(conn):
    return {t: int(conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0])
            for t in BUSINESS_TABLES}


def _existing(conn):
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name LIKE 'email_engagement_%'"
    )
    return {str(r[0]) for r in rows}


def _validate(conn):
    have = _existing(conn)
    if have != set(TABLES):
        raise RuntimeError(f"Unexpected email engagement tables: {sorted(have)}")
    for table in TABLES:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if not REQUIRED[table].issubset(cols):
            raise RuntimeError(f"Incomplete table {table}: {sorted(cols)}")
    indexes = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' "
        "AND name LIKE 'idx_engagement_%'"
    )}
    expected = {"idx_engagement_tokens_email",
                "idx_engagement_customer_time",
                "idx_engagement_email_time"}
    if not expected.issubset(indexes):
        raise RuntimeError(f"Missing tracking indexes: {sorted(expected-indexes)}")


def _statements():
    text = MIGRATION.read_text(encoding="utf-8")
    statements = []
    for chunk in text.split(";"):
        sql = re.sub(r"(?m)^\s*--[^\n]*$", "", chunk).strip()
        if not sql:
            continue
        if not re.match(
            r"(?is)^CREATE\s+(?:TABLE|INDEX)\s+IF\s+NOT\s+EXISTS\s+"
            r"(?:email_engagement_|idx_engagement_)[a-z0-9_]+\s*\b", sql,
        ):
            raise RuntimeError("Migration contains a non-additive SQL statement")
        statements.append(sql)
    if len(statements) != 9:
        raise RuntimeError(f"Expected 6 tables + 3 indexes; got {len(statements)}")
    return statements


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--no-backup-owner-approved-20261117", action="store_true")
    options = parser.parse_args()
    if options.apply and not options.no_backup_owner_approved_20261117:
        parser.error("Owner no-backup schema migration decision must be explicit")
    if not options.apply and options.no_backup_owner_approved_20261117:
        parser.error("No-backup acknowledgement only belongs to --apply")
    conn = _connect()
    try:
        counts = _business_counts(conn)
        existing = _existing(conn)
        if existing and existing != set(TABLES):
            raise RuntimeError(f"Partial/conflicting migration; manual review: {sorted(existing)}")
        if not options.apply:
            if existing:
                _validate(conn)
            print({"mode": "read_only", "existing_tables": sorted(existing),
                   "business_counts": counts, "ready_to_apply": not existing})
            return
        statements = _statements()
        conn.execute("BEGIN IMMEDIATE")
        if not existing:
            for statement in statements:
                conn.execute(statement)
        _validate(conn)
        after = _business_counts(conn)
        if counts != after:
            raise RuntimeError("Unexpected business table row count change")
        conn.commit()
        print({"mode": "applied" if not existing else "already_present",
               "created_tables": list(TABLES), "business_counts_unchanged": after,
               "no_backup": True, "tracking_enabled": False})
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
