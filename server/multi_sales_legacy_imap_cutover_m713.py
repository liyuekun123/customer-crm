"""M713: read-only safety fence between legacy global IMAP and personal workers.

An account that is the current physical legacy mailbox must not be polled by
the new account Worker until BOTH streams have a coherent cursor handoff and
the physical service has a required, pinned M710 signing key.

This module never seeds cursors, changes mailbox records, calls IMAP or sends.
Cutover configuration alone is not an authorization or proof of readiness.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import multi_sales_imap_attestation_m710 as SIGN
import multi_sales_legacy_transport_provenance_m714 as LEGACY_PROVENANCE


CUTOVER_ENV = "CRM_LEGACY_INBOUND_CUTOVER_ACCOUNT_ID"
LEGACY_MAIL_ENV = "CRM_MAILBOX_ID"


def _configured_account() -> str:
    return str(os.environ.get(CUTOVER_ENV) or "").strip()

def legacy_scanner_frozen(conn_factory=None) -> bool:
    """A selected cutover STOPS the old scanner even if new setup is invalid.

    The former readiness-dependent guard could resume legacy scans when a
    trust pin or owner binding changed *after* the new worker had ingested
    mail. That would race two cursors. Freeze old first; let the new worker
    fail closed until all its conditions are met. Backout is an explicit
    controlled 4180 restart with this cutover setting removed.
    """
    if _configured_account():
        return True
    # Even a partial account cursor is durable evidence a migration could
    # have started. A lost activation flag must not restart old IMAP readers
    # after the new Worker has processed any email.
    if conn_factory is None:
        return False
    address=_legacy_address()
    if not address:
        return False
    conn=None
    try:
        conn=conn_factory()
        return bool(conn.execute(
            """SELECT 1 FROM email_account_sync_cursors cursor
               JOIN channel_accounts account ON account.id=cursor.account_id
               WHERE account.company_id='LANJING' AND account.channel='email'
                 AND lower(account.address_normalized)=? LIMIT 1""",
            (address,),
        ).fetchone())
    except (sqlite3.Error,OSError,ValueError,TypeError):
        return True  # Fail closed.
    finally:
        if conn is not None:
            conn.close()


def _legacy_address() -> str:
    return str(os.environ.get(LEGACY_MAIL_ENV) or "").strip().lower()


def _approved_accounts() -> set[str]:
    raw = os.environ.get("CRM_MULTI_INBOUND_ACCOUNT_IDS", "")
    return {x.strip() for x in raw.split(",") if x.strip()}


def _pin_file() -> str:
    return os.environ.get("LANJING_IMAP_TRUSTED_KEYS_FILE") or str(
        Path(__file__).resolve().parents[1] /
        "runtime/imap_attestation_public_keys.json")


def _legacy_state(conn, stream: str, folder: str, address: str):
    return conn.execute(
        """SELECT uidvalidity,last_uid FROM email_sync_state
           WHERE scope=? AND folder=?""",
        (f"{stream}:{folder}:{address}", folder),
    ).fetchone()


def assess(conn: sqlite3.Connection, account_id: str | None = None) -> dict:
    """Check all required properties without changing a single DB row."""
    target = _configured_account()
    account = str(account_id or target)
    reasons = []
    if not target or account != target:
        reasons.append("cutover_not_selected")
    address = _legacy_address()
    if not address:
        reasons.append("legacy_mailbox_not_configured")
    if not (
        os.environ.get("CRM_MULTI_INBOUND_APPLY_ENABLED") == "1"
        and os.environ.get("CRM_MULTI_INBOUND_WORKER_ENABLED") == "1"
        and os.environ.get("CRM_NATIVE_EMPLOYEE_ROUTING") == "1"
        and os.environ.get("CRM_ACTIVE_COMPANY") == "LANJING"
        and os.environ.get("CRM_MULTI_USER_AUTH") == "0"
    ):
        reasons.append("native_worker_not_commissioned")
    if account not in _approved_accounts():
        reasons.append("account_not_in_worker_allowlist")
    # The pre-M3 sent history has no account_id. The new strict matcher
    # otherwise quarantines every legitimate reply to those messages.
    # Explicitly commission the read-only physical SMTP queue proof before
    # the global legacy inbox is retired.
    if not LEGACY_PROVENANCE.enabled():
        reasons.append("legacy_outbound_queue_provenance_not_commissioned")

    rows = conn.execute(
        """SELECT c.address_normalized,c.enabled,c.verification_status,
                  p.status,p.transport_key, b.user_id
           FROM channel_accounts c
           LEFT JOIN mailbox_transport_profiles p
             ON p.mailbox_account_id=c.id
           JOIN user_channel_bindings b ON b.account_id=c.id
           JOIN crm_users u ON u.id=b.user_id
           WHERE c.id=? AND c.company_id='LANJING' AND c.channel='email'
             AND b.active=1 AND b.permission='owner'
             AND u.status='active' AND u.role IN ('admin','sales')""",
        (account,),
    ).fetchall()
    if (len(rows) != 1 or str(rows[0][0]).lower() != address
            or rows[0][2] != "verified"
            or rows[0][3] != "ready"
            or str(rows[0][4] or "") != "http://127.0.0.1:4192"):
        reasons.append("legacy_physical_mailbox_binding_not_verified")

    try:
        path = _pin_file()
        if (not SIGN.load_pin(path,account)
                or not SIGN.signing_required(path,account)):
            reasons.append("signed_service_not_strictly_required")
    except (OSError,ValueError,TypeError):
        reasons.append("signed_service_public_policy_invalid")

    for stream, folder_env in (
        ("replies","EMAIL_REPLY_FOLDER"),
        ("bounces","EMAIL_BOUNCE_FOLDER"),
    ):
        folder = str(os.environ.get(folder_env) or "INBOX")
        # The personal worker's folder must match the old scanner. No
        # same-UID assumption is permitted across independent IMAP folders.
        if folder != "INBOX":
            reasons.append(f"{stream}_folder_not_supported_for_cutover")
            continue
        legacy = _legacy_state(conn,stream,folder,address)
        personal = conn.execute(
            """SELECT uidvalidity,last_uid FROM email_account_sync_cursors
               WHERE account_id=? AND stream=? AND folder=?""",
            (account,stream,folder),
        ).fetchone()
        if (not legacy or not legacy[0] or not personal or not personal[0]
            or str(legacy[0])!=str(personal[0])
            or int(personal[1]) < int(legacy[1])):
            reasons.append(f"{stream}_cursor_handoff_unverified")

    return {
        "ok":not reasons,"account_id":account,"mailbox":address,
        "ready_for_atomic_service_restart":not reasons,
        "reasons":reasons,
        "writes_performed":False,
    }


def current_legacy_cutover_active(conn_factory) -> bool:
    """Block the old scanners only when the new path really is ready."""
    target = _configured_account()
    if not target:
        return False
    conn = conn_factory()
    try:
        return assess(conn,target)["ok"]
    except (sqlite3.Error,OSError,ValueError,TypeError):
        return False
    finally:
        conn.close()


def _step5_unified_personal_worker_allowed(conn: sqlite3.Connection,
                                           account_id: str, address: str) -> bool:
    """Post-Step5 handoff: require CURRENT read-only full runtime readiness.

    The M715 4192 pin/cursor proof is obsolete after the actual single-writer
    migration. Never treat a launch flag, a cursor, or a running 4193 listener
    alone as authorization to resume Alex IMAP; verify the whole cutover.
    """
    if (_configured_account()
            or os.environ.get("CRM_ACTIVE_COMPANY") != "LANJING"
            or os.environ.get("CRM_MULTI_USER_AUTH") != "0"
            or os.environ.get("CRM_NATIVE_EMPLOYEE_ROUTING") != "1"
            or os.environ.get("CRM_MULTI_INBOUND_WORKER_ENABLED") != "1"
            or os.environ.get("CRM_MULTI_INBOUND_APPLY_ENABLED") != "1"
            or os.environ.get("LANJING_4193_STEP4_INBOUND_TRANSPORT_ENABLED") != "1"
            or os.environ.get("EMAIL_MCP_HTTP_URL") != "http://127.0.0.1:4193"
            or account_id not in _approved_accounts()):
        return False
    rows = conn.execute(
        """SELECT a.address_normalized,a.verification_status,p.status,
                  p.transport_key,b.user_id
           FROM channel_accounts a
           JOIN mailbox_transport_profiles p ON p.mailbox_account_id=a.id
           JOIN user_channel_bindings b ON b.account_id=a.id
             AND b.active=1 AND b.permission='owner'
           JOIN crm_users u ON u.id=b.user_id AND u.status='active'
             AND u.role IN ('admin','sales')
           WHERE a.id=? AND a.company_id='LANJING' AND a.channel='email'""",
        (account_id,),
    ).fetchall()
    if (len(rows) != 1 or str(rows[0][0]).lower() != address
            or rows[0][1] != "verified" or rows[0][2] != "ready"
            or rows[0][3] != "http://127.0.0.1:4193"):
        return False
    # This existing verifier checks the stop-writer proofs, BOTH fresh account
    # pin policies, the unified 4193 hub, and exact queue/owner bindings.
    # It performs no SMTP/IMAP and does not create credentials or DB writes.
    from scripts.verify_step5_runtime_ready import status as runtime_ready
    return runtime_ready() == "ready"


def permit_personal_worker(conn_factory, account_id: str) -> bool:
    """New 4192 Worker may never race the legacy global inbox scanner."""
    address = _legacy_address()
    if not address:
        return True
    conn = conn_factory()
    try:
        row = conn.execute(
            "SELECT address_normalized FROM channel_accounts WHERE id=?",
            (account_id,),
        ).fetchone()
        if row is None or str(row[0]).lower() != address:
            return True
        if os.environ.get("LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED") == "1":
            return _step5_unified_personal_worker_allowed(conn,account_id,address)
        return assess(conn,account_id)["ok"]
    except (sqlite3.Error,OSError,ValueError,TypeError,ImportError):
        return False
    finally:
        conn.close()
