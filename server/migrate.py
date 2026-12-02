"""幂等数据库迁移（UP-01..UP-20 新增字段与索引）。

用法：
    ./.venv/bin/python server/migrate.py            # 仅开发库补列 + 建索引 + 建新表
    ./.venv/bin/python server/migrate.py --check     # 只报告差异，不改动

已存在的库不会因为 schema.sql 的 CREATE TABLE IF NOT EXISTS 而获得新列，
所以必须走这里的 ALTER TABLE。
"""
import json
import os
import sys

import database_access as DB_ACCESS  # noqa: E402
from db import get_conn, init_db, DB_PATH  # noqa: E402
from email_outbox_service import backfill_content_hashes  # noqa: E402

# table -> [(column, DDL 类型)]
WANTED = {
    "customers": [
        ("tz", "TEXT"),
        ("status_raw", "TEXT"),
        ("group_name", "TEXT"),
        ("source_ref", "TEXT"),
        ("send_local_time", "TEXT"),
        ("merged_into", "TEXT"),
        ("lifecycle_state", "TEXT"),
        ("lifecycle_source", "TEXT"),
        ("lifecycle_updated_at", "TEXT"),
        ("account_tier", "TEXT"),
        ("relationship_state", "TEXT"),
        ("relationship_reason", "TEXT"),
        ("relationship_updated_at", "TEXT"),
    ],
    "contacts": [
        ("email_mx", "INTEGER"),
        ("verify_result", "TEXT"),
        ("verify_note", "TEXT"),
    ],
    "events": [
        ("batch", "TEXT"),
        ("intent", "TEXT"),
        ("bounce_addr", "TEXT"),
        ("bounce_reason", "TEXT"),
        ("message_id", "TEXT"),
    ],
    "tasks": [
        ("kind", "TEXT NOT NULL DEFAULT 'action'"),
        ("priority", "TEXT"),
        ("note", "TEXT"),
        ("updated_at", "TEXT"),
        ("is_send", "INTEGER NOT NULL DEFAULT 0"),
        ("sent_event_id", "TEXT"),
        ("claimed_by", "TEXT"),
        ("claimed_at", "TEXT"),
        ("lease_until", "TEXT"),
        ("last_run_id", "TEXT"),
        ("processing_state", "TEXT NOT NULL DEFAULT 'idle'"),
        ("inferred_task_type", "TEXT"),
        ("inference_source", "TEXT"),
        ("inference_confidence", "REAL"),
        ("inference_rule_version", "TEXT"),
        ("task_type", "TEXT"),
        ("rule_version", "TEXT"),
        ("trigger_type", "TEXT"),
        ("trigger_at", "TEXT"),
        ("attempt_index", "INTEGER"),
        ("max_attempts", "INTEGER"),
        ("requires_approval", "INTEGER"),
        ("auto_policy", "TEXT"),
        ("policy_json", "TEXT"),
        ("source_task_id", "TEXT REFERENCES tasks(id) ON DELETE SET NULL"),
        ("source_event_id", "TEXT REFERENCES events(id) ON DELETE SET NULL"),
        ("worker_state", "TEXT"),
        ("last_worker_at", "TEXT"),
        ("next_worker_at", "TEXT"),
        ("migration_version", "TEXT"),
        ("opportunity_id", "TEXT REFERENCES sales_opportunities(id) ON DELETE SET NULL"),
    ],
    "task_gates": [
        ("schedule_version", "TEXT NOT NULL DEFAULT 'gate-recovery-v1'"),
        ("next_check_at", "TEXT"),
        ("last_recovery_at", "TEXT"),
        ("last_result", "TEXT"),
        ("exhausted_at", "TEXT"),
        ("last_research_at", "TEXT"),
        ("next_retry_at", "TEXT"),
        ("finalized_at", "TEXT"),
        ("final_disposition", "TEXT"),
        ("paused_from_status", "TEXT"),
    ],
    "email_outbox": [
        ("reply_to_inbound_id", "TEXT"),
        ("in_reply_to", "TEXT"),
        ("references_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("needs_attention", "INTEGER NOT NULL DEFAULT 0"),
        ("delivery_status", "TEXT"),
        ("bounced_recipients_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("last_bounce_at", "TEXT"),
        ("last_bounce_reason", "TEXT"),
        ("recipient_results_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("ai_provider", "TEXT"),
        ("ai_model", "TEXT"),
        ("ai_prompt_version", "TEXT"),
        ("ai_context_hash", "TEXT"),
        ("ai_metadata_json", "TEXT NOT NULL DEFAULT '{}'"),
    ],
    "whatsapp_outbox": [
        ("bridge_request_hash", "TEXT"),
        ("ai_provider", "TEXT"),
        ("ai_model", "TEXT"),
        ("ai_prompt_version", "TEXT"),
        ("ai_context_hash", "TEXT"),
        ("ai_metadata_json", "TEXT NOT NULL DEFAULT '{}'"),
    ],
    "whatsapp_inbound": [("metadata_json", "TEXT NOT NULL DEFAULT '{}'")],
    "email_bounces": [("imap_uidvalidity", "TEXT NOT NULL DEFAULT ''")],
    "email_bounce_unparsed": [
        ("final_classification", "TEXT"),
        ("final_rule_version", "TEXT"),
        ("classified_at", "TEXT"),
        ("applied_bounce_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
    ],
    "email_sync_state": [("uidvalidity", "TEXT")],
    "email_inbound": [
        ("ai_ignored_at", "TEXT"),
        ("ai_ignored_reason", "TEXT"),
        ("ai_ignored_by", "TEXT"),
    ],
    "email_reply_analysis_revision": [
        ("base_context_hash", "TEXT"),
    ],
    "quotes": [
        ("opportunity_id", "TEXT REFERENCES sales_opportunities(id) ON DELETE SET NULL"),
        ("unit", "TEXT"),
        ("qty", "TEXT"),
        ("moq", "TEXT"),
        ("packing", "TEXT"),
        ("created_at", "TEXT"),
    ],
    "products": [
        ("aliases", "TEXT"),
        ("source", "TEXT"),
    ],
    "prospect_candidates": [
        ("discovery_run_id", "TEXT"),
        ("email", "TEXT"),
        ("phone", "TEXT"),
        ("linkedin_url", "TEXT"),
        ("contact_research_status", "TEXT NOT NULL DEFAULT 'not_started'"),
        ("contact_research_attempts", "INTEGER NOT NULL DEFAULT 0"),
        ("last_contact_research_at", "TEXT"),
        ("contact_research_outcome", "TEXT"),
        ("next_contact_review_at", "TEXT"),
        ("hold_reason", "TEXT"),
        ("target_country", "TEXT"),
        ("country_validation_status", "TEXT NOT NULL DEFAULT 'unknown'"),
        ("country_validation_reason", "TEXT"),
        ("country_validation_signals_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("buyer_fit", "TEXT"),
        ("buyer_fit_reason", "TEXT"),
        ("buyer_fit_signals_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("review_priority", "INTEGER NOT NULL DEFAULT 0"),
        ("review_tier", "TEXT NOT NULL DEFAULT 'low'"),
        ("review_priority_reason", "TEXT"),
    ],
    "discovery_market_references": [
        ("identity_key", "TEXT"), ("country", "TEXT"), ("product_code", "TEXT"), ("category", "TEXT"),
        ("source_kind", "TEXT"), ("source_name", "TEXT"), ("source_url", "TEXT"), ("period", "TEXT"),
        ("metric", "TEXT"), ("value", "TEXT"), ("unit", "TEXT"), ("hs_code", "TEXT"),
        ("commodity_description", "TEXT"), ("reporter", "TEXT"), ("partner", "TEXT"), ("notes", "TEXT"),
        ("provenance", "TEXT NOT NULL DEFAULT 'manual:web'"), ("created_at", "TEXT"), ("updated_at", "TEXT"),
    ],
    "prospect_evidence": [
        ("metadata_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("provenance", "TEXT"),
        ("observed_at", "TEXT"),
    ],
    "prospect_contacts": [
        ("name", "TEXT"),
        ("job_title", "TEXT"),
        ("department", "TEXT"),
        ("role_type", "TEXT NOT NULL DEFAULT 'unknown'"),
        ("email", "TEXT"),
        ("phone", "TEXT"),
        ("whatsapp", "TEXT"),
        ("linkedin", "TEXT"),
        ("is_gateway", "INTEGER NOT NULL DEFAULT 0"),
        ("gateway_reason", "TEXT"),
        ("wa_lookup_status", "TEXT NOT NULL DEFAULT 'not_checked'"),
        ("wa_checked_at", "TEXT"),
        ("wa_lookup_source", "TEXT"),
        ("wa_lookup_job_id", "TEXT"),
        ("source_type", "TEXT NOT NULL DEFAULT 'manual'"),
        ("source_url", "TEXT"),
        ("source_text", "TEXT"),
        ("confidence", "REAL NOT NULL DEFAULT 0"),
        ("confidence_reason", "TEXT"),
        ("verification_reason", "TEXT"),
        ("verification_signals_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("role_reason", "TEXT"),
        ("role_signals_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("verification_status", "TEXT NOT NULL DEFAULT 'discovered'"),
        ("is_primary", "INTEGER NOT NULL DEFAULT 0"),
        ("is_fallback", "INTEGER NOT NULL DEFAULT 0"),
        ("created_at", "TEXT"),
        ("updated_at", "TEXT"),
    ],
    "discovery_providers": [
        ("provider_type", "TEXT NOT NULL DEFAULT 'exhibition_directory'"),
        ("display_name", "TEXT NOT NULL DEFAULT 'Exhibition Directory'"),
        ("is_enabled", "INTEGER NOT NULL DEFAULT 0"),
        ("config_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("created_at", "TEXT"),
        ("updated_at", "TEXT"),
    ],
    "discovery_runs": [
        ("queries_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("intent_stats_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("funnel_stats_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("progress_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("settings_snapshot_json", "TEXT NOT NULL DEFAULT '{}'"),
    ],
}


def existing_cols(conn, table):
    import database_access as DB_ACCESS
    return DB_ACCESS.table_columns(conn, table)



def ensure_wanted_columns(conn, *, check_only=False):
    """Add missing columns before schema.sql creates indexes that reference them."""
    added = []
    for table, cols in WANTED.items():
        have = existing_cols(conn, table)
        if not have:
            continue
        for col, ddl in cols:
            if col in have:
                continue
            added.append(f"{table}.{col}")
            if not check_only:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                have.add(col)
    return added


def backfill_task_rule_schema(conn) -> int:
    """Move P1 classifier versions out of P2's reserved rule_version field.

    Only known classifier-version values are moved. Structured Task Rule fields
    stay NULL for all legacy Tasks, so merely applying P2.1 cannot change P1
    execution semantics.
    """
    cols = existing_cols(conn, "tasks")
    required = {"rule_version", "inference_rule_version"}
    if not required.issubset(cols):
        return 0
    cur = conn.execute(
        """UPDATE tasks
           SET inference_rule_version=rule_version,
               rule_version=NULL
           WHERE (inference_rule_version IS NULL OR trim(inference_rule_version)='')
             AND rule_version LIKE 'task-classifier-%'"""
    )
    return int(cur.rowcount or 0)


EXPECTED_TABLES = (
    "task_gates", "discovery_source_registry", "prospect_quality_scores", "prospect_quality_transitions",
    "prospect_seed_links", "prospect_timing_signals",
    "customer_dispositions", "customer_triggers", "policy_decisions",
)


def missing_expected_tables(conn) -> list[str]:
    import database_access as DB_ACCESS
    if DB_ACCESS.db_dialect(conn) == "postgresql":
        rows = {
            r[0] for r in conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = ANY(current_schemas(false))"
            )
        }
    else:
        rows = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    return [name for name in EXPECTED_TABLES if name not in rows]


def run_data_backfills(conn) -> int:
    moved_classifier_versions = backfill_task_rule_schema(conn)
    backfill_content_hashes(conn)
    if "contact_research_attempts" in existing_cols(conn, "prospect_candidates"):
        conn.execute(
            """UPDATE prospect_candidates
               SET contact_research_attempts=1,
                   last_contact_research_at=COALESCE(last_contact_research_at,updated_at),
                   contact_research_outcome=COALESCE(
                       contact_research_outcome,
                       CASE contact_research_status
                         WHEN 'general_contact_only' THEN 'general_contact_only'
                         WHEN 'no_contact_found' THEN 'no_contact_found'
                         WHEN 'needs_manual_review' THEN 'needs_manual_review'
                         WHEN 'contact_found' THEN 'historical_candidates_found'
                         WHEN 'researching' THEN 'researching'
                         ELSE NULL
                       END
                   )
               WHERE COALESCE(contact_research_attempts,0)=0
                 AND COALESCE(contact_research_status,'not_started')<>'not_started'"""
        )
        conn.execute(
            DB_ACCESS.sql_for(
                conn,
                sqlite="""UPDATE prospect_candidates
                   SET next_contact_review_at=datetime(COALESCE(updated_at,created_at,CURRENT_TIMESTAMP), '+30 days'),
                       hold_reason=COALESCE(NULLIF(hold_reason,''),'历史暂缓记录 · 自动补30天复查')
                   WHERE discovery_status='on_hold'
                     AND (next_contact_review_at IS NULL OR trim(next_contact_review_at)='')""",
                pg="""UPDATE prospect_candidates
                   SET next_contact_review_at=to_char(
                           (CASE WHEN pg_input_is_valid(COALESCE(updated_at,created_at),'timestamp')
                                 THEN COALESCE(updated_at,created_at)::timestamp
                                 ELSE now() AT TIME ZONE 'UTC' END) + interval '30 days',
                           'YYYY-MM-DD HH24:MI:SS'),
                       hold_reason=COALESCE(NULLIF(hold_reason,''),'历史暂缓记录 · 自动补30天复查')
                   WHERE discovery_status='on_hold'
                     AND (next_contact_review_at IS NULL OR trim(next_contact_review_at)='')""",
            )
        )
    if "base_context_hash" in existing_cols(conn, "email_reply_analysis_revision"):
        rows = conn.execute(
            """SELECT id,revision_no,previous_snapshot_json
               FROM email_reply_analysis_revision
               WHERE base_context_hash IS NULL OR base_context_hash=''"""
        ).fetchall()
        for row in rows:
            try:
                snap = json.loads(row["previous_snapshot_json"] or "{}")
            except Exception:
                snap = {}
            prior_hash = str(snap.get("input_hash") or "").strip()
            if prior_hash and int(row["revision_no"] or 0) == 2:
                conn.execute(
                    "UPDATE email_reply_analysis_revision SET base_context_hash=? WHERE id=?",
                    (prior_hash, row["id"]),
                )
    conn.commit()
    return moved_classifier_versions


def main():
    check_only = "--check" in sys.argv
    if check_only:
        # The historical --check path used get_conn(), which opens a writable
        # database and may create an empty file. Audit never needs that.
        from contextlib import closing
        with closing(DB_ACCESS.open_readonly(DB_PATH, rows=True)) as conn:
            with DB_ACCESS.read_snapshot(conn):
                added=ensure_wanted_columns(conn,check_only=True)
                missing=missing_expected_tables(conn)
        print(f"数据库：{os.path.basename(DB_PATH)}")
        print(f"新增列 {len(added)} 个（--check 模式，未落库）")
        print(f"缺少新表 {len(missing)} 个（--check 模式，未落库）")
        for table in missing:print("  + table",table)
        for col in added:print("  +",col)
        if not added and not missing:print("  无差异，已是最新")
        return
    from db import LANJING_PRODUCTION_DB_PATH, PRODUCTION_DB_PATH
    if os.path.realpath(DB_PATH) in {LANJING_PRODUCTION_DB_PATH,PRODUCTION_DB_PATH}:
        raise SystemExit("Production legacy migrate refused: use read-only --check; "
                         "schema writes require separately approved migration and backup decision")
    conn = get_conn()

    # 顺序很重要：必须先补列，再跑 schema.sql。
    # 因为 schema.sql 里有 CREATE INDEX ... ON customers(merged_into) 这类新索引，
    # 若列还没加上，CREATE INDEX 会直接报 "no such column"。
    added = ensure_wanted_columns(conn, check_only=check_only)
    missing_tables = missing_expected_tables(conn)

    if not check_only:
        conn.commit()
        init_db(conn)         # 建新表 / 新索引 / FTS 虚表
        moved_classifier_versions = run_data_backfills(conn)

    if not check_only and moved_classifier_versions:
        print(f"P1 classifier rule_version 已迁移 {moved_classifier_versions} 条到 inference_rule_version")

    print(f"数据库：{os.path.basename(DB_PATH)}")
    print(f"新增列 {len(added)} 个" + ("（--check 模式，未落库）" if check_only else ""))
    if check_only:
        print(f"缺少新表 {len(missing_tables)} 个（--check 模式，未落库）")
        for table in missing_tables:
            print("  + table", table)
    for a in added:
        print("  +", a)
    if not added and not (check_only and missing_tables):
        print("  无差异，已是最新")

    conn.close()


if __name__ == "__main__":
    main()
