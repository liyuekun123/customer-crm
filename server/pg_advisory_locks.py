"""Centralized PostgreSQL advisory lock registry for CRM.

All 64-bit / 32-bit PostgreSQL advisory lock IDs used across the server MUST be
registered here so no two subsystems can accidentally collide.

Rules:
- Never hold any advisory lock across AI provider calls, HTTP requests, or
  heavyweight full-queue scans.
- Always use transaction-scoped locks (`pg_advisory_xact_lock`) with a bounded
  `SET LOCAL lock_timeout` so locks auto-release on commit/rollback and cannot
  hang worker threads indefinitely.
"""
from __future__ import annotations

import logging

import database_access as DB_ACCESS

logger = logging.getLogger(__name__)

# ---- Existing registered lock IDs (do not reuse) ----
ORCHESTRATOR_CHECKPOINT_LOCK = 76431001    # database_access.py / orchestrator_checkpoint_repository.py
TASK_CLAIM_AND_REVIEW_LOCK = 76431002      # task_claim_repository.py / postgres_internal_review_worker.py
GENERAL_TASK_WORKER_LOCK = 76431003        # postgres_general_task_worker.py
PROCUREMENT_AND_DISCOVERY_LOCK = 76431004  # procurement/discovery/promotion admission
PROVIDER_AUDIT_LOCK = 76431005             # provider_audit_repository.py
PROCUREMENT_WORKER_LOCK = 76431006         # postgres_runtime_pool.py (session-scoped)
QEV_ADMISSION_LOCK = 76431007              # qev_repository.py
PROCUREMENT_BUDGET_LOCK = 76431008         # postgres_runtime_pool.py (session-scoped)

# ---- Newly allocated independent lock IDs ----
PROSPECT_BUDGET_RESERVE_LOCK = 76431009    # prospect_research_continuity.reserve()
MAILBOX_SCHEDULE_LOCK_NS = 76431010        # 2-arg namespace (76431010, hashtext(mailbox_key))
COMMERCIAL_RELEASE_LOCK_NS = 76431011      # 2-arg namespace (76431011, hashtext(customer_id))

ALL_REGISTERED_LOCKS = {
    "ORCHESTRATOR_CHECKPOINT_LOCK": ORCHESTRATOR_CHECKPOINT_LOCK,
    "TASK_CLAIM_AND_REVIEW_LOCK": TASK_CLAIM_AND_REVIEW_LOCK,
    "GENERAL_TASK_WORKER_LOCK": GENERAL_TASK_WORKER_LOCK,
    "PROCUREMENT_AND_DISCOVERY_LOCK": PROCUREMENT_AND_DISCOVERY_LOCK,
    "PROVIDER_AUDIT_LOCK": PROVIDER_AUDIT_LOCK,
    "PROCUREMENT_WORKER_LOCK": PROCUREMENT_WORKER_LOCK,
    "QEV_ADMISSION_LOCK": QEV_ADMISSION_LOCK,
    "PROCUREMENT_BUDGET_LOCK": PROCUREMENT_BUDGET_LOCK,
    "PROSPECT_BUDGET_RESERVE_LOCK": PROSPECT_BUDGET_RESERVE_LOCK,
    "MAILBOX_SCHEDULE_LOCK_NS": MAILBOX_SCHEDULE_LOCK_NS,
    "COMMERCIAL_RELEASE_LOCK_NS": COMMERCIAL_RELEASE_LOCK_NS,
}

DEFAULT_LOCK_TIMEOUT_MS = 5000


def acquire_xact_lock(
    conn,
    lock_id: int,
    *,
    subkey: str | None = None,
    timeout_ms: int = DEFAULT_LOCK_TIMEOUT_MS,
) -> bool:
    """Acquire a transaction-scoped PostgreSQL advisory lock with bounded lock_timeout.

    Returns True if a PostgreSQL lock was acquired, False on SQLite (where
    `BEGIN IMMEDIATE` already provides single-writer exclusion).
    """
    if DB_ACCESS.db_dialect(conn) != "postgresql":
        return False
    bounded_ms = max(100, min(int(timeout_ms), 60000))
    use_qmark = bool(getattr(conn, "_is_pg_compat", False))
    conn.execute(f"SET LOCAL lock_timeout = '{bounded_ms}ms'")
    if subkey is None:
        sql = (
            "SELECT pg_catalog.pg_advisory_xact_lock(?)"
            if use_qmark
            else "SELECT pg_catalog.pg_advisory_xact_lock(%s)"
        )
        conn.execute(sql, (int(lock_id),))
    else:
        key = str(subkey).strip().casefold()
        if not key:
            raise ValueError("Advisory lock subkey must be non-empty")
        sql = (
            "SELECT pg_catalog.pg_advisory_xact_lock(?, pg_catalog.hashtext(?))"
            if use_qmark
            else "SELECT pg_catalog.pg_advisory_xact_lock(%s, pg_catalog.hashtext(%s))"
        )
        conn.execute(sql, (int(lock_id), key))
    return True
