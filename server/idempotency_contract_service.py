"""Read-only idempotency contract for CRM automatic workflows."""
from __future__ import annotations

from typing import Any

from db import get_conn

VERSION = "idempotency-contract-v1"

EMAIL_ACTIVE = ("draft", "awaiting_approval", "approved", "scheduled", "sending")
WA_ACTIVE = (
    "draft", "awaiting_approval", "approved", "scheduled", "sending",
    "awaiting_confirmation",
)

_REQUIRED_NAMED_INDEXES = {
    "email_outbox": {
        "idx_email_outbox_one_active_task",
        "idx_email_outbox_mcp_msgid_unique",
        "idx_email_outbox_smtp_msgid_unique",
    },
    "whatsapp_outbox": {
        "idx_whatsapp_outbox_one_active_task",
        "idx_whatsapp_outbox_bridge_task",
    },
    "customers": {
        "idx_customers_prospect_source_ref_unique",
    },
    "prospect_contacts": {
        "idx_prospect_contacts_wa_lookup_job_unique",
    },
    "task_gates": {
        "idx_task_gates_one_open",
    },
    "worker_orchestrator_runs": {
        "idx_worker_orchestrator_one_running",
    },
}

_REQUIRED_TRIGGERS = {
    "trg_email_outbox_one_active_cross_insert",
    "trg_email_outbox_one_active_cross_update",
    "trg_whatsapp_outbox_one_active_cross_insert",
    "trg_whatsapp_outbox_one_active_cross_update",
}


def _pg_index_aliases(table: str, expected_names: set[str] | frozenset[str]) -> dict[str, str]:
    import hashlib
    return {
        "p3idx_" + hashlib.sha256(repr((table, n)).encode()).hexdigest()[:24]: n
        for n in expected_names
    }


def _named_indexes(conn, table: str) -> dict[str, dict[str, Any]]:
    import database_access as DB_ACCESS
    out = {}
    if DB_ACCESS.db_dialect(conn) == "postgresql":
        aliases = _pg_index_aliases(table, _REQUIRED_NAMED_INDEXES.get(table, set()))
        rows = conn.execute(
            """SELECT idx.relname AS name,
                      i.indisunique AS is_unique,
                      ARRAY(
                          SELECT pg_get_indexdef(i.indexrelid, k + 1, true)
                          FROM generate_subscripts(i.indkey, 1) AS k
                          ORDER BY k
                      ) AS cols
               FROM pg_index i
               JOIN pg_class idx ON idx.oid = i.indexrelid
               JOIN pg_class tbl ON tbl.oid = i.indrelid
               JOIN pg_namespace ns ON ns.oid = tbl.relnamespace
               WHERE tbl.relname = %s
                 AND ns.nspname = ANY(current_schemas(false))""",
            (table,),
        ).fetchall()
        for r in rows:
            cols = [str(c).strip('"') for c in (r["cols"] or [])]
            entry = {"name": r["name"], "unique": 1 if r["is_unique"] else 0, "columns": cols}
            out[r["name"]] = entry
            if r["name"] in aliases:
                out[aliases[r["name"]]] = entry
        return out
    for row in conn.execute(f"PRAGMA index_list({table})"):
        d = dict(row)
        d["columns"] = [
            r["name"] for r in conn.execute(f"PRAGMA index_info({d['name']})")
        ]
        out[d["name"]] = d
    return out


def _has_unique_columns(conn, table: str, columns: list[str]) -> bool:
    wanted = list(columns)
    for item in _named_indexes(conn, table).values():
        if int(item.get("unique") or 0) and item.get("columns") == wanted:
            return True
    return False


def _rows(conn, sql: str) -> list[dict]:
    return [dict(r) for r in conn.execute(sql)]


def snapshot(*, conn=None) -> dict[str, Any]:
    own = conn is None
    conn = conn or get_conn()
    try:
        schema_gaps: list[dict[str, Any]] = []
        index_status = {}
        for table, expected in _REQUIRED_NAMED_INDEXES.items():
            actual = _named_indexes(conn, table)
            missing = sorted(expected - set(actual))
            index_status[table] = {
                "required": sorted(expected),
                "missing": missing,
            }
            if missing:
                schema_gaps.append({
                    "code": "missing_idempotency_index",
                    "table": table,
                    "indexes": missing,
                })

        bounce_identity_current = _has_unique_columns(
            conn, "email_bounces",
            ["imap_folder", "imap_uidvalidity", "imap_uid", "recipient"],
        )
        # Some production databases predate uidvalidity on email_bounces and
        # retain the table-level UNIQUE(folder, uid, recipient). That legacy
        # key is stricter for deduplication (although less precise across an
        # IMAP UIDVALIDITY reset), so it still satisfies the idempotency
        # contract and is surfaced explicitly below.
        bounce_identity_legacy_stricter = _has_unique_columns(
            conn, "email_bounces",
            ["imap_folder", "imap_uid", "recipient"],
        )
        structural_uniques = {
            "email_inbound_imap_identity": _has_unique_columns(
                conn, "email_inbound",
                ["imap_folder", "imap_uidvalidity", "imap_uid"],
            ),
            "email_bounce_identity": (
                bounce_identity_current or bounce_identity_legacy_stricter
            ),
            "notification_dedupe_key": _has_unique_columns(
                conn, "crm_notifications", ["dedupe_key"]
            ),
            "followup_generation_task": _has_unique_columns(
                conn, "email_followup_generation", ["task_id"]
            ),
            "reply_analysis_inbound": _has_unique_columns(
                conn, "email_reply_analysis", ["inbound_id"]
            ),
        }
        for name, ready in structural_uniques.items():
            if not ready:
                schema_gaps.append({
                    "code": "missing_structural_unique",
                    "constraint": name,
                })

        import database_access as DB_ACCESS
        if DB_ACCESS.db_dialect(conn) == "postgresql":
            present = {
                (r[0], r[1])
                for r in conn.execute(
                    """SELECT c.relname, t.tgname
                       FROM pg_trigger t
                       JOIN pg_class c ON c.oid = t.tgrelid
                       JOIN pg_namespace n ON n.oid = c.relnamespace
                       WHERE NOT t.tgisinternal
                         AND n.nspname = ANY(current_schemas(false))"""
                )
            }
            missing_triggers = []
            if ("email_outbox", "p3_active_task_guard") not in present:
                missing_triggers.append("email_outbox.p3_active_task_guard")
            if ("whatsapp_outbox", "p3_active_task_guard") not in present:
                missing_triggers.append("whatsapp_outbox.p3_active_task_guard")
        else:
            triggers = {
                r["name"]
                for r in conn.execute(
                    """SELECT name FROM sqlite_master
                       WHERE type='trigger'"""
                )
            }
            missing_triggers = sorted(_REQUIRED_TRIGGERS - triggers)
        if missing_triggers:
            schema_gaps.append({
                "code": "missing_cross_channel_trigger",
                "triggers": missing_triggers,
            })

        gc_id = DB_ACCESS.sql_for(conn, sqlite="GROUP_CONCAT(id)", pg="STRING_AGG(id::text, ',')")
        invalid_ts_expr = DB_ACCESS.sql_for(
            conn,
            sqlite="datetime(send_at_beijing) IS NULL",
            pg="NOT pg_input_is_valid(btrim(send_at_beijing), 'timestamp')",
        )
        violations = {
            "active_email_same_task": _rows(conn, f"""
                SELECT task_id,COUNT(*) n,{gc_id} ids
                FROM email_outbox
                WHERE task_id IS NOT NULL
                  AND status IN ('draft','awaiting_approval','approved','scheduled','sending')
                GROUP BY task_id HAVING COUNT(*)>1
            """),
            "active_whatsapp_same_task": _rows(conn, f"""
                SELECT task_id,COUNT(*) n,{gc_id} ids
                FROM whatsapp_outbox
                WHERE task_id IS NOT NULL
                  AND status IN ('draft','awaiting_approval','approved','scheduled',
                                 'sending','awaiting_confirmation')
                GROUP BY task_id HAVING COUNT(*)>1
            """),
            "cross_channel_active_same_task": _rows(conn, """
                SELECT e.task_id,e.id email_id,w.id whatsapp_id
                FROM email_outbox e
                JOIN whatsapp_outbox w ON w.task_id=e.task_id
                WHERE e.task_id IS NOT NULL
                  AND e.status IN ('draft','awaiting_approval','approved','scheduled','sending')
                  AND w.status IN ('draft','awaiting_approval','approved','scheduled',
                                   'sending','awaiting_confirmation')
            """),
            "duplicate_email_mcp_msgid": _rows(conn, f"""
                SELECT email_mcp_msgid,COUNT(*) n,{gc_id} ids
                FROM email_outbox
                WHERE trim(COALESCE(email_mcp_msgid,''))<>''
                GROUP BY email_mcp_msgid HAVING COUNT(*)>1
            """),
            "duplicate_smtp_message_id": _rows(conn, f"""
                SELECT smtp_message_id,COUNT(*) n,{gc_id} ids
                FROM email_outbox
                WHERE trim(COALESCE(smtp_message_id,''))<>''
                GROUP BY smtp_message_id HAVING COUNT(*)>1
            """),
            "duplicate_bridge_task_id": _rows(conn, f"""
                SELECT bridge_task_id,COUNT(*) n,{gc_id} ids
                FROM whatsapp_outbox
                WHERE trim(COALESCE(bridge_task_id,''))<>''
                GROUP BY bridge_task_id HAVING COUNT(*)>1
            """),
            "scheduled_email_missing_mcp_binding": _rows(conn, """
                SELECT id,customer_id,task_id,send_at_beijing,scheduled_at
                FROM email_outbox
                WHERE status='scheduled'
                  AND (
                    trim(COALESCE(email_mcp_msgid,''))=''
                    OR trim(COALESCE(scheduled_at,''))=''
                  )
            """),
            "scheduled_whatsapp_missing_bridge_binding": _rows(conn, """
                SELECT id,customer_id,task_id,send_at_beijing,scheduled_at
                FROM whatsapp_outbox
                WHERE status='scheduled'
                  AND (
                    trim(COALESCE(bridge_task_id,''))=''
                    OR trim(COALESCE(scheduled_at,''))=''
                  )
            """),
            "scheduled_email_invalid_plan_time": _rows(conn, f"""
                SELECT id,customer_id,task_id,send_at_beijing,scheduled_at
                FROM email_outbox
                WHERE status='scheduled'
                  AND (
                    trim(COALESCE(send_at_beijing,''))=''
                    OR {invalid_ts_expr}
                  )
            """),
            "scheduled_whatsapp_invalid_plan_time": _rows(conn, f"""
                SELECT id,customer_id,task_id,send_at_beijing,scheduled_at
                FROM whatsapp_outbox
                WHERE status='scheduled'
                  AND (
                    trim(COALESCE(send_at_beijing,''))=''
                    OR {invalid_ts_expr}
                  )
            """),
            "duplicate_notification_key": _rows(conn, """
                SELECT dedupe_key,COUNT(*) n
                FROM crm_notifications
                GROUP BY dedupe_key HAVING COUNT(*)>1
            """),
            "duplicate_email_inbound_identity": _rows(conn, """
                SELECT imap_folder,imap_uidvalidity,imap_uid,COUNT(*) n
                FROM email_inbound
                GROUP BY imap_folder,imap_uidvalidity,imap_uid
                HAVING COUNT(*)>1
            """),
            "duplicate_open_gate": _rows(conn, """
                SELECT task_id,COUNT(*) n
                FROM task_gates WHERE status='open'
                GROUP BY task_id HAVING COUNT(*)>1
            """),
            "duplicate_followup_generation": _rows(conn, """
                SELECT task_id,COUNT(*) n
                FROM email_followup_generation
                GROUP BY task_id HAVING COUNT(*)>1
            """),
            "duplicate_reply_analysis": _rows(conn, """
                SELECT inbound_id,COUNT(*) n
                FROM email_reply_analysis
                GROUP BY inbound_id HAVING COUNT(*)>1
            """),
            "duplicate_prospect_source_ref": _rows(conn, f"""
                SELECT source_ref,COUNT(*) n,{gc_id} ids
                FROM customers
                WHERE source_primary='Prospect Discovery'
                  AND trim(COALESCE(source_ref,''))<>''
                GROUP BY source_ref HAVING COUNT(*)>1
            """),
            "duplicate_wa_lookup_job_id": _rows(conn, f"""
                SELECT wa_lookup_job_id,COUNT(*) n,{gc_id} ids
                FROM prospect_contacts
                WHERE trim(COALESCE(wa_lookup_job_id,''))<>''
                GROUP BY wa_lookup_job_id HAVING COUNT(*)>1
            """),
            "promoted_candidate_missing_customer": _rows(conn, """
                SELECT p.id,p.crm_customer_id
                FROM prospect_candidates p
                LEFT JOIN customers c ON c.id=p.crm_customer_id
                WHERE p.discovery_status='promoted_to_crm'
                  AND (p.crm_customer_id IS NULL OR c.id IS NULL)
            """),
        }
        violation_count = sum(len(v) for v in violations.values())

        mechanisms = {
            "worker_restart": {
                "guard": "DB one-running Orchestrator + startup orphan recovery",
                "hard_constraint": "idx_worker_orchestrator_one_running",
            },
            "uvicorn_reload": {
                "guard": "process_restart_recovery closes orphan running cycle before new thread",
            },
            "same_task_rerun": {
                "guard": "per-task active outbox unique indexes + cross-channel triggers",
            },
            "ai_timeout": {
                "guard": "provider failure persists retry Gate/notification; no fallback draft",
            },
            "db_transaction_retry": {
                "guard": "SQLite UNIQUE/trigger invariants reject duplicate side effects",
            },
            "email_mcp_sync_retry": {
                "guard": (
                    "IMAP identity UNIQUE + external_id row claim + unique MCP/SMTP ids "
                    "+ durable result reconciliation"
                ),
            },
            "wa_lookup_retry": {
                "guard": (
                    "pending job_id reuse + transport failure remains pending + "
                    "unique wa_lookup_job_id"
                ),
            },
            "promotion_retry": {
                "guard": (
                    "promoted_to_crm idempotent return + unique Prospect Discovery source_ref"
                ),
            },
            "notification_retry": {
                "guard": "crm_notifications.dedupe_key UNIQUE + occurrence_count reuse",
            },
        }

        guarantees = {
            "no_duplicate_send_draft": (
                not index_status["email_outbox"]["missing"]
                and not index_status["whatsapp_outbox"]["missing"]
                and not missing_triggers
                and not violations["active_email_same_task"]
                and not violations["active_whatsapp_same_task"]
                and not violations["cross_channel_active_same_task"]
            ),
            "no_duplicate_promotion": (
                not index_status["customers"]["missing"]
                and not violations["duplicate_prospect_source_ref"]
                and not violations["promoted_candidate_missing_customer"]
            ),
            "no_duplicate_schedule_send_identity": (
                not violations["duplicate_email_mcp_msgid"]
                and not violations["duplicate_smtp_message_id"]
                and not violations["duplicate_bridge_task_id"]
            ),
            "scheduled_dispatch_has_durable_binding": (
                not violations["scheduled_email_missing_mcp_binding"]
                and not violations["scheduled_whatsapp_missing_bridge_binding"]
            ),
            "scheduled_dispatch_has_valid_plan_time": (
                not violations["scheduled_email_invalid_plan_time"]
                and not violations["scheduled_whatsapp_invalid_plan_time"]
            ),
            "no_duplicate_alert": (
                structural_uniques["notification_dedupe_key"]
                and not violations["duplicate_notification_key"]
            ),
            "no_duplicate_wa_lookup_job": (
                not index_status["prospect_contacts"]["missing"]
                and not violations["duplicate_wa_lookup_job_id"]
            ),
        }

        complete = (
            not schema_gaps
            and violation_count == 0
            and all(guarantees.values())
        )
        return {
            "version": VERSION,
            "read_only": True,
            "complete": complete,
            "schema_gaps": schema_gaps,
            "violation_count": violation_count,
            "violations": violations,
            "guarantees": guarantees,
            "mechanisms": mechanisms,
            "indexes": index_status,
            "structural_uniques": structural_uniques,
            "structural_unique_details": {
                "email_bounce_identity_mode": (
                    "uidvalidity_aware"
                    if bounce_identity_current
                    else (
                        "legacy_stricter_without_uidvalidity"
                        if bounce_identity_legacy_stricter
                        else "missing"
                    )
                ),
            },
            "cross_channel_triggers": {
                "required": sorted(_REQUIRED_TRIGGERS),
                "missing": missing_triggers,
            },
        }
    finally:
        if own:
            conn.close()
