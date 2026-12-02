"""Read-only audit-contract coverage scanner.

It does not mutate CRM data.  The goal is to make the automation audit
requirements measurable before adding or changing persistent audit fields.
"""
from __future__ import annotations

from typing import Any

from db import get_conn

VERSION = "automation-audit-contract-v1"

_REQUIRED_CHANGE_LOG = {
    "entity",
    "entity_id",
    "field",
    "old_value",
    "new_value",
    "actor",
    "reason",
    "changed_at",
}
_REQUIRED_ENHANCED_CHANGE_LOG = {
    "worker_run_id",
    "evidence_json",
}
_PROVIDER_FIELDS = {
    "ai_provider",
    "ai_model",
    "ai_prompt_version",
    "content_hash",
}
_AUTO_ACTORS = {
    "agent",
    "task_worker",
    "lifecycle_worker",
    "gate_recovery",
    "system",
}


def _columns(conn, table: str) -> set[str]:
    import database_access as DB_ACCESS
    return DB_ACCESS.table_columns(conn, table)


def _provider_audit(conn, table: str, window_start: str | None = None) -> dict[str, Any]:
    cols = _columns(conn, table)
    missing_columns = sorted(_PROVIDER_FIELDS - cols)
    if missing_columns:
        return {
            "table": table,
            "schema_ready": False,
            "missing_columns": missing_columns,
            "provider_rows": 0,
            "incomplete_rows": None,
            "incomplete_rows_in_window": None,
            "incomplete_rows_before_window": None,
        }
    provider_rows = int(conn.execute(
        f"""SELECT COUNT(*) FROM {table}
            WHERE ai_provider IS NOT NULL OR ai_prompt_version IS NOT NULL"""
    ).fetchone()[0])
    incomplete = int(conn.execute(
        f"""SELECT COUNT(*) FROM {table}
            WHERE (ai_provider IS NOT NULL OR ai_prompt_version IS NOT NULL)
              AND (
                trim(COALESCE(ai_provider,''))=''
                OR trim(COALESCE(ai_model,''))=''
                OR trim(COALESCE(ai_prompt_version,''))=''
                OR trim(COALESCE(content_hash,''))=''
              )"""
    ).fetchone()[0])
    recent_incomplete = None
    historic_incomplete = None
    if window_start:
        recent_incomplete = int(conn.execute(
            f"""SELECT COUNT(*) FROM {table}
                WHERE (ai_provider IS NOT NULL OR ai_prompt_version IS NOT NULL)
                  AND (trim(COALESCE(ai_provider,''))=''
                    OR trim(COALESCE(ai_model,''))=''
                    OR trim(COALESCE(ai_prompt_version,''))=''
                    OR trim(COALESCE(content_hash,''))='')
                  AND created_at>=?""",
            (window_start,),
        ).fetchone()[0])
        historic_incomplete = incomplete - recent_incomplete
    return {
        "table": table,
        "schema_ready": True,
        "missing_columns": [],
        "provider_rows": provider_rows,
        "incomplete_rows": incomplete,
        "incomplete_rows_in_window": recent_incomplete,
        "incomplete_rows_before_window": historic_incomplete,
    }


def snapshot(*, recent_limit: int = 500, conn=None,
             window_start: str | None = None) -> dict[str, Any]:
    own = conn is None
    conn = conn or get_conn()
    try:
        change_cols = _columns(conn, "change_log")
        base_missing = sorted(_REQUIRED_CHANGE_LOG - change_cols)
        enhanced_missing = sorted(_REQUIRED_ENHANCED_CHANGE_LOG - change_cols)
        cap = max(1, min(int(recent_limit or 500), 5000))

        automatic_rows = int(conn.execute(
            """SELECT COUNT(*) FROM (
                 SELECT id FROM change_log
                 WHERE actor IN ('agent','task_worker','lifecycle_worker',
                                 'gate_recovery','system')
                 ORDER BY id DESC LIMIT ?
               )""",
            (cap,),
        ).fetchone()[0])
        missing_reason = int(conn.execute(
            """SELECT COUNT(*) FROM (
                 SELECT reason FROM change_log
                 WHERE actor IN ('agent','task_worker','lifecycle_worker',
                                 'gate_recovery','system')
                 ORDER BY id DESC LIMIT ?
               ) WHERE trim(COALESCE(reason,''))=''""",
            (cap,),
        ).fetchone()[0])
        missing_actor = int(conn.execute(
            """SELECT COUNT(*) FROM (
                 SELECT actor FROM change_log
                 ORDER BY id DESC LIMIT ?
               ) WHERE trim(COALESCE(actor,''))=''""",
            (cap,),
        ).fetchone()[0])

        task_worker_rows = int(conn.execute(
            """SELECT COUNT(*) FROM change_log cl
               JOIN tasks t ON t.id=cl.entity_id
               WHERE cl.actor='task_worker' AND cl.entity='tasks'"""
        ).fetchone()[0])
        task_worker_with_run = int(conn.execute(
            """SELECT COUNT(*) FROM change_log cl
               JOIN tasks t ON t.id=cl.entity_id
               WHERE cl.actor='task_worker' AND cl.entity='tasks'
                 AND trim(COALESCE(t.last_run_id,''))<>''"""
        ).fetchone()[0])

        provider = {
            "email_outbox": _provider_audit(conn, "email_outbox", window_start),
            "whatsapp_outbox": _provider_audit(conn, "whatsapp_outbox", window_start),
        }
        provider_incomplete = sum(
            int(x.get("incomplete_rows") or 0) for x in provider.values()
        )
        provider_incomplete_recent = sum(
            int(x.get("incomplete_rows_in_window") or 0) for x in provider.values()
        ) if window_start else provider_incomplete

        worker_run_schema = {
            "worker_orchestrator_runs": sorted(
                {"id", "status", "started_at", "finished_at", "result_json"}
                - _columns(conn, "worker_orchestrator_runs")
            ),
            "worker_orchestrator_steps": sorted(
                {"id", "run_id", "step_name", "status", "started_at",
                 "finished_at", "result_json", "error"}
                - _columns(conn, "worker_orchestrator_steps")
            ),
            "agent_work_runs": sorted(
                {"id", "status", "started_at", "finished_at", "result_json"}
                - _columns(conn, "agent_work_runs")
            ),
        }

        gaps = []
        if base_missing:
            gaps.append({
                "code": "change_log_base_schema_missing",
                "fields": base_missing,
            })
        if enhanced_missing:
            gaps.append({
                "code": "change_log_run_evidence_missing",
                "fields": enhanced_missing,
                "recommendation": (
                    "add nullable worker_run_id and evidence_json; keep existing "
                    "change_log API backward-compatible"
                ),
            })
        if missing_reason:
            gaps.append({
                "code": "automatic_change_reason_missing",
                "count": missing_reason,
                "sample_window": automatic_rows,
            })
        if provider_incomplete:
            gaps.append({
                "code": "provider_audit_metadata_incomplete",
                "count": provider_incomplete,
            })
        for table, missing in worker_run_schema.items():
            if missing:
                gaps.append({
                    "code": "worker_run_schema_missing",
                    "table": table,
                    "fields": missing,
                })

        # Full historical audit debt remains visible in gaps/complete.
        # Operational acceptance only blocks for current-window provider
        # omissions; it must not turn an October legacy row into a November
        # production incident. Schema and missing change reasons still block.
        operational_gaps = [
            g for g in gaps
            if g["code"] != "provider_audit_metadata_incomplete"
            or provider_incomplete_recent > 0
        ]
        return {
            "version": VERSION,
            "read_only": True,
            "requirements": {
                "worker_run_id": not bool(enhanced_missing),
                "actor": "actor" in change_cols and missing_actor == 0,
                "before_state": "old_value" in change_cols,
                "after_state": "new_value" in change_cols,
                "reason": "reason" in change_cols and missing_reason == 0,
                "source_evidence": "evidence_json" in change_cols,
                "provider_model_prompt_content_hash": provider_incomplete == 0,
                "timestamp": "changed_at" in change_cols,
            },
            "change_log": {
                "columns": sorted(change_cols),
                "base_missing": base_missing,
                "enhanced_missing": enhanced_missing,
                "recent_automatic_rows_checked": automatic_rows,
                "recent_automatic_missing_reason": missing_reason,
                "recent_missing_actor": missing_actor,
                "task_worker_task_changes": task_worker_rows,
                "task_worker_task_changes_with_task_last_run_id": task_worker_with_run,
            },
            "provider_outbox": provider,
            "provider_incomplete_recent": provider_incomplete_recent,
            "provider_incomplete_historical": (
                provider_incomplete - provider_incomplete_recent
            ) if window_start else 0,
            "worker_run_schema_missing": worker_run_schema,
            "gaps": gaps,
            "complete": not bool(gaps),
            "operational_gaps": operational_gaps,
            "operational_complete": not bool(operational_gaps),
            "window_start": window_start,
        }
    finally:
        if own:
            conn.close()
