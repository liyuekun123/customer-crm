"""Immutable review-history archive when pre-send email drafts are deleted (P1-07).

Preserves every decision/review row from child FK tables BEFORE detaching
foreign-key references in child -> parent order so PostgreSQL FK deletion
never throws HTTP 500 AND audit/Agent research can always reconstruct why a
draft was held, reviewed, rewritten, or deleted.
"""
from __future__ import annotations

import base64
import json
import uuid
import zlib

import database_access as DB_ACCESS
from db import now_str

ARCHIVE_TABLE = "deleted_email_review_archives"
ZLIB_PREFIX = "zlib:b64:"
COMPRESS_THRESHOLD_BYTES = 4096

# Strict child -> parent FK deletion order (lanjing_manual_info_followup_targets
# references lanjing_manual_info_followup_requests(email_id), so targets MUST go first!).
REVIEW_TABLES_IN_DETACH_ORDER: tuple[tuple[str, str], ...] = (
    ("lanjing_manual_info_followup_targets", "email_id"),
    ("lanjing_manual_info_followup_requests", "email_id"),
    ("lanjing_generic_draft_reviews", "email_id"),
    ("personal_email_content_reviews", "email_id"),
    ("email_suspended_outbox_reviews", "email_id"),
)

NULLABLE_REFERENCE_TABLES: tuple[tuple[str, str], ...] = (
    ("lanjing_manual_info_followup_targets", "new_email_id"),
    ("email_bounce_contact_recovery", "replacement_draft_id"),
    ("ai_reply_clarifications", "resumed_outbox_id"),
)


def ensure_schema(conn) -> None:
    """Create the immutable archive table if missing (SQLite & PostgreSQL safe)."""
    if DB_ACCESS.table_exists(conn, ARCHIVE_TABLE):
        return
    conn.execute(
        f"""CREATE TABLE IF NOT EXISTS {ARCHIVE_TABLE} (
            id            TEXT PRIMARY KEY,
            email_id      TEXT NOT NULL,
            customer_id   TEXT,
            source_table  TEXT NOT NULL,
            row_count     INTEGER NOT NULL DEFAULT 0,
            snapshot_json TEXT NOT NULL,
            deleted_by    TEXT NOT NULL,
            deleted_at    TEXT NOT NULL,
            reason        TEXT
        )"""
    )
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS idx_deleted_review_archives_email ON {ARCHIVE_TABLE}(email_id)"
    )
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS idx_deleted_review_archives_customer ON {ARCHIVE_TABLE}(customer_id, deleted_at)"
    )


def _encode_snapshot(rows: list[dict]) -> str:
    raw = json.dumps(rows, ensure_ascii=False, sort_keys=True, default=str)
    body = raw.encode("utf-8")
    if len(body) >= COMPRESS_THRESHOLD_BYTES:
        packed = base64.b64encode(zlib.compress(body, 6)).decode("ascii")
        candidate = ZLIB_PREFIX + packed
        if len(candidate) < len(raw):
            return candidate
    return raw


def _decode_snapshot(raw: str) -> list[dict]:
    if not raw:
        return []
    text = str(raw)
    if text.startswith(ZLIB_PREFIX):
        packed = base64.b64decode(text[len(ZLIB_PREFIX):].encode("ascii"))
        text = zlib.decompress(packed).decode("utf-8")
    parsed = json.loads(text)
    return parsed if isinstance(parsed, list) else [parsed]


def archive_and_detach_before_delete(
    conn,
    *,
    email_id: str,
    customer_id: str | None,
    actor: str,
    reason: str = "删除邮件草稿",
) -> dict:
    """Archive all related review rows and safely detach FK links inside caller's transaction.

    Caller MUST own the surrounding explicit transaction (`BEGIN IMMEDIATE` ... `commit/rollback`)
    so archival, child detach, draft delete, recovery, and change_log stay 100% atomic.
    """
    ensure_schema(conn)
    stamp = now_str()
    archived_tables: dict[str, int] = {}
    total_archived_rows = 0

    # 1. Snapshot and persist all related review rows BEFORE any delete.
    for tbl, col in REVIEW_TABLES_IN_DETACH_ORDER:
        if not DB_ACCESS.table_exists(conn, tbl):
            continue
        found = [
            dict(r)
            for r in conn.execute(f"SELECT * FROM {tbl} WHERE {col}=?", (email_id,)).fetchall()
        ]
        if not found:
            continue
        aid = f"DRA-{uuid.uuid4().hex[:12].upper()}"
        conn.execute(
            f"""INSERT INTO {ARCHIVE_TABLE}(
                    id, email_id, customer_id, source_table, row_count,
                    snapshot_json, deleted_by, deleted_at, reason
                ) VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                aid,
                email_id,
                customer_id,
                tbl,
                len(found),
                _encode_snapshot(found),
                actor,
                stamp,
                reason,
            ),
        )
        archived_tables[tbl] = len(found)
        total_archived_rows += len(found)

    # 2. Detach child -> parent FK rows in strict dependency order.
    for tbl, col in REVIEW_TABLES_IN_DETACH_ORDER:
        if DB_ACCESS.table_exists(conn, tbl):
            conn.execute(f"DELETE FROM {tbl} WHERE {col}=?", (email_id,))

    # 3. Nullify nullable cross-table draft pointers.
    for tbl, col in NULLABLE_REFERENCE_TABLES:
        if DB_ACCESS.table_exists(conn, tbl):
            conn.execute(f"UPDATE {tbl} SET {col}=NULL WHERE {col}=?", (email_id,))

    return {
        "archived_tables": archived_tables,
        "archived_rows": total_archived_rows,
        "deleted_at": stamp,
    }


def list_archives(
    conn,
    *,
    email_id: str | None = None,
    customer_id: str | None = None,
    limit: int = 100,
) -> list[dict]:
    """Read-only accessor for downstream audit and Agent research."""
    if not DB_ACCESS.table_exists(conn, ARCHIVE_TABLE):
        return []
    where: list[str] = []
    params: list = []
    if email_id:
        where.append("email_id = ?")
        params.append(email_id)
    if customer_id:
        where.append("customer_id = ?")
        params.append(customer_id)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    cap = max(1, min(int(limit or 100), 500))
    params.append(cap)
    rows = conn.execute(
        f"""SELECT id, email_id, customer_id, source_table, row_count,
                   snapshot_json, deleted_by, deleted_at, reason
            FROM {ARCHIVE_TABLE}{clause}
            ORDER BY deleted_at DESC, id DESC LIMIT ?""",
        params,
    ).fetchall()
    out: list[dict] = []
    for r in rows:
        item = dict(r)
        item["rows"] = _decode_snapshot(item.pop("snapshot_json", ""))
        out.append(item)
    return out
