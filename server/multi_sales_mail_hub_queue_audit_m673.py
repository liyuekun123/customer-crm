"""Read-only validation of a disabled employee-private queue.

No provisioning, enqueue, claiming, SMTP, Keychain, or schema mutation.
An existing queue is accepted only if it is empty and explicitly disabled.
"""
from __future__ import annotations

import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
import stat

import multi_sales_mail_hub_runtime_m659 as RUNTIME


class QueueAuditError(ValueError):
    pass


def inspect(spec):
    if RUNTIME._unsafe_path(spec.queue_path):
        raise QueueAuditError("Unsafe private mailbox path")
    for folder in (spec.queue_path.parent.parent,spec.queue_path.parent):
        if (not folder.is_dir() or folder.is_symlink() or
            stat.S_IMODE(folder.stat().st_mode)&0o077):
            raise QueueAuditError("Private directory permissions invalid")
    files=(spec.control_path,spec.queue_path)
    for path in files:
        if path.is_symlink() or (path.exists() and
            (not path.is_file() or stat.S_IMODE(path.stat().st_mode)&0o077)):
            raise QueueAuditError("Private mailbox file unsafe")
    if not any(path.exists() for path in files):
        return {"state":"absent","queue_present":False,"job_count":0,
                "can_send":False}
    if not all(path.exists() for path in files):
        raise QueueAuditError("Partially configured mailbox storage")
    if RUNTIME._read_control(spec)!="provisioned_inactive":
        raise QueueAuditError("Account control identity conflict")
    try:
        with closing(SQLITE.read_only(spec.queue_path.resolve(),timeout=4)) as conn:
            conn.execute("PRAGMA query_only=ON")
            if conn.execute("PRAGMA quick_check").fetchone()[0]!="ok":
                raise QueueAuditError("Queue integrity failure")
            rows=conn.execute("""SELECT slot,account_id,owner_user_id,
                        sender,dispatch_enabled,schema_version
                        FROM m673_queue_identity LIMIT 2""").fetchall()
            if rows!=[(spec.slot,spec.account_id,spec.owner_user_id,
                        spec.sender,0,1)]:
                raise QueueAuditError("Queue identity or release gate differs")
            job_count=conn.execute(
                "SELECT count(*) FROM m673_held_jobs").fetchone()[0]
            if job_count:
                raise QueueAuditError("Unknown queued jobs require reconciliation")
    except (OSError,sqlite3.Error) as exc:
        raise QueueAuditError("Private queue unreadable") from exc
    return {"state":"disabled_empty","queue_present":True,"job_count":0,
            "can_send":False}
