"""Historical Luoke canonical-identity reconciliation for existing Lanjing accounts.

Only exact, explicitly merged Luoke archive records with UNIQUE historical
canonical target are eligible. No operational CRM child rows can be moved here:
cases with such rows are held for separately reviewed normal CRM merge.

Historical account links and knowledge usage logs remain on the original
retired account so every archived Luoke ID stays retrievable.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sqlite3

import legacy_customer_knowledge as LUOKE

VERSION = "lanjing-historical-canonical-v1"
METADATA_ONLY = frozenset({"lanjing_history_links", "lanjing_knowledge_usage_log"})


def _reference_tables(conn):
    """Enumerate, instead of guessing, all FK children of customers."""
    result = []
    names = [
        str(r["name"]) for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    ]
    for table in names:
        for fk in conn.execute('PRAGMA foreign_key_list("' + table.replace('"', '""') + '")'):
            if fk["table"] == "customers":
                result.append((table, str(fk["from"])))
    return result


def _business_refs(conn, cid, tables):
    refs = {}
    for table, column in tables:
        if table in METADATA_ONLY:
            continue
        t = '"' + table.replace('"', '""') + '"'
        f = '"' + column.replace('"', '""') + '"'
        n = conn.execute(f'SELECT COUNT(*) FROM {t} WHERE {f}=?', (cid,)).fetchone()[0]
        if n:
            refs[table] = refs.get(table, 0) + n
    return refs


def _archive_candidates(archive=None):
    selected, source_type = LUOKE.archive_path(archive)
    with LUOKE._connect_archive(selected) as historical:
        old = [dict(x) for x in historical.execute(
            "SELECT id,name,exclude_reason FROM customers WHERE excluded=1 "
            "AND exclude_reason LIKE '已合并到 %' ORDER BY id"
        )]
    return old, selected, source_type


def plan(conn, *, archive=None):
    old, selected, archive_kind = _archive_candidates(archive)
    links = {
        row["legacy_customer_id"]: row["lanjing_customer_id"]
        for row in conn.execute("SELECT legacy_customer_id,lanjing_customer_id FROM lanjing_history_links")
    }
    fk_tables = _reference_tables(conn)
    eligible = []
    held = []
    already = []
    for record in old:
        old_id = record["id"]
        target = LUOKE.exact_archive_merge_target(old_id, path=selected)
        if not target:
            held.append({"legacy_customer_id": old_id, "reason": "archive_target_ambiguous_or_missing"})
            continue
        target_id = target["legacy_customer_id"]
        drop_id = links.get(old_id)
        keep_id = links.get(target_id)
        if not drop_id or not keep_id or drop_id == keep_id:
            held.append({"legacy_customer_id": old_id, "reason": "missing_or_ambiguous_lanjing_lineage"})
            continue
        drop_row = conn.execute("SELECT * FROM customers WHERE id=?", (drop_id,)).fetchone()
        keep_row = conn.execute("SELECT * FROM customers WHERE id=?", (keep_id,)).fetchone()
        if not drop_row or not keep_row:
            held.append({"legacy_customer_id":old_id, "reason":"missing_customer_row"})
            continue
        drop, keep = dict(drop_row), dict(keep_row)
        if drop.get("merged_into") == keep_id:
            already.append({"drop":drop_id, "keep":keep_id, "legacy_source":old_id})
            continue
        if drop.get("merged_into") or keep.get("merged_into"):
            held.append({"legacy_customer_id":old_id, "reason":"existing_other_merge"})
            continue
        if not drop["excluded"] or drop.get("status") != "待人工审核":
            held.append({"legacy_customer_id":old_id, "reason":"source_no_longer_held_for_historical_review"})
            continue
        if drop.get("source_ref") != "LUOKE:" + old_id or keep.get("source_ref") != "LUOKE:" + target_id:
            held.append({"legacy_customer_id":old_id, "reason":"source_lineage_mismatch"})
            continue
        if drop.get("profile_md") or drop.get("notes"):
            held.append({"legacy_customer_id":old_id, "reason":"source_has_unique_research_or_notes"})
            continue
        refs = _business_refs(conn, drop_id, fk_tables)
        if refs:
            held.append({"legacy_customer_id":old_id, "reason":"source_has_business_records",
                         "tables":refs})
            continue
        eligible.append({
            "drop":drop_id, "keep":keep_id,
            "drop_name":drop["name"], "keep_name":keep["name"],
            "original_excluded":drop["excluded"],
            "original_exclude_reason":drop.get("exclude_reason"),
            "legacy_source":old_id, "legacy_primary":target_id,
            "basis":target["match_basis"],
            "primary_existing_excluded":bool(keep["excluded"]),
            "no_contact_status_change":True,
        })
    return {
        "version":VERSION, "archive_type":archive_kind,
        "eligible":eligible, "held":held, "already_merged":already,
        "counts":{"eligible":len(eligible), "held":len(held), "already":len(already)},
        "read_only":True,
    }


def apply(conn, *, archive=None, actor="lanjing-merge-migration"):
    """Atomic canonicalization; only after backup and explicit migration approval."""
    import services as SV
    conn.execute("BEGIN IMMEDIATE")
    try:
        before = plan(conn, archive=archive)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS lanjing_historical_merge_audit(
                drop_customer_id TEXT PRIMARY KEY,
                keep_customer_id TEXT NOT NULL,
                archived_drop_id TEXT NOT NULL,
                archived_keep_id TEXT NOT NULL,
                drop_original_excluded INTEGER NOT NULL,
                drop_original_exclude_reason TEXT,
                evidence_basis TEXT NOT NULL,
                merged_at TEXT NOT NULL,
                operator TEXT NOT NULL
            )"""
        )
        moved = []
        for item in before["eligible"]:
            drop, keep = item["drop"], item["keep"]
            canonical = dict(conn.execute(
                "SELECT id,name,aliases,excluded,status,merged_into FROM customers WHERE id=?",
                (keep,),
            ).fetchone())
            # Preserve the prior name as an alias so searches still find the primary.
            aliases = str(canonical.get("aliases") or "").strip()
            existing_tokens = [x.strip().casefold() for x in aliases.replace("|", ";").split(";")]
            extra_name = item["drop_name"].strip()
            if extra_name and extra_name.casefold() not in existing_tokens and extra_name.casefold() != canonical["name"].casefold():
                aliases = aliases + ("; " if aliases else "") + extra_name
                conn.execute("UPDATE customers SET aliases=?,updated_at=? WHERE id=?",
                             (aliases, now, keep))
            current = conn.execute("SELECT merged_into,excluded,exclude_reason FROM customers WHERE id=?",
                                   (drop,)).fetchone()
            if current["merged_into"]:
                raise RuntimeError("Merge source changed while running: " + drop)
            conn.execute(
                """UPDATE customers
                   SET merged_into=?,excluded=1,exclude_reason=?,updated_at=?
                   WHERE id=? AND merged_into IS NULL""",
                (keep, "已合并到 " + item["keep_name"], now, drop),
            )
            conn.execute(
                """INSERT INTO lanjing_historical_merge_audit
                   (drop_customer_id,keep_customer_id,archived_drop_id,archived_keep_id,
                    drop_original_excluded,drop_original_exclude_reason,evidence_basis,
                    merged_at,operator)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (drop,keep,item["legacy_source"],item["legacy_primary"],
                 current["excluded"],current["exclude_reason"],item["basis"],now,actor),
            )
            SV.log_change(conn, "customers", drop, "merged_into",
                          current["merged_into"], keep,
                          reason="按洛可已明确的历史同实体合并记录归并；原始限制保留在审计；不解除禁发",
                          actor=actor)
            moved.append({"drop":drop,"keep":keep})
        conn.commit()
        return {
            "ok":True, "version":VERSION, "merged":moved, "merged_count":len(moved),
            "held":before["held"], "already_merged":before["already_merged"],
            "history_links_unchanged":True,
            "operational_records_moved":0,
            "outbound_actions":0,
        }
    except Exception:
        conn.rollback()
        raise
