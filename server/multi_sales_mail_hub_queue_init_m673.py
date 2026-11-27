"""Explicit per-employee EMPTY and permanently disabled storage enrollment.

Only writes two account-private SQLite files. It does not touch formal CRM,
legacy Iris queue, SMTP, IMAP, Keychain, message data or launchd services.
The schema has no send/claim API; jobs cannot be inserted without a later
separately reviewed migration. An incomplete enrollment fails closed.
"""
from __future__ import annotations

import os
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
import stat
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_queue_audit_m673 as AUDIT


class QueueEnrollmentError(ValueError):
    pass


def _validate(crm_db:Path,root:Path,owner:str,account:str):
    try:
        info=HUB.inspect_readonly(crm_db,owner,account)
        spec=RUNTIME.spec_for(info,root)
    except (HUB.MailHubRegistryError,RUNTIME.RuntimeIsolationError):
        raise QueueEnrollmentError("Formal employee identity unavailable") from None
    if (not info["current_transport_is_4193"]
        or info["outbound_enabled"] is not False
        or spec.sender==HUB.LEGACY_ALEX
        or RUNTIME._unsafe_path(spec.queue_path)):
        raise QueueEnrollmentError("Real mailbox not eligible for disabled storage")
    try:
        present=AUDIT.inspect(spec)
    except AUDIT.QueueAuditError:
        raise QueueEnrollmentError("Private mailbox storage is inconsistent") from None
    return spec,present


def enroll_disabled(crm_db:Path,root:Path,owner:str,account:str):
    """Creates only the empty dormant control+queue pair.

    Existing valid enrollment is idempotent; partial or corrupted storage is
    never automatically deleted/repaired. SQLite's attached-database
    transaction is used for both private files on the same local filesystem.
    Explicit caller must separately verify legacy SMTP gates are disabled.
    """
    spec,state=_validate(crm_db,root,owner,account)
    return _initialize_disabled(spec,state)


def _initialize_disabled(spec,state):
    if state["state"]=="disabled_empty":
        return {"state":"disabled_empty","created":False,"can_send":False}
    if state["state"]!="absent":
        raise QueueEnrollmentError("Existing storage requires reconciliation")
    # Disallow a per-account daemon from accidentally inheriting other
    # mailbox authentication/transport context into the initializer.
    if any(os.environ.get(k) for k in
           ("MAIL_PASS","MAIL_USER","QUEUE_DB","SMTP_HOST","IMAP_HOST")):
        raise QueueEnrollmentError("Transport environment must not be inherited")
    folder=spec.queue_path.parent
    if folder.is_symlink() or stat.S_IMODE(folder.stat().st_mode)&0o077:
        raise QueueEnrollmentError("Private directory permission mismatch")
    mask=os.umask(0o077)
    try:
        # Both files belong to the same filesystem/directory. No WAL mode:
        # SQLite can recover the attached DB commit with a super-journal.
        with closing(SQLITE.open_connection(spec.control_path,mode="create",timeout=10,
                                               isolation_level=None)) as conn:
            conn.execute("ATTACH DATABASE ? AS mailq",(str(spec.queue_path),))
            conn.execute("PRAGMA main.journal_mode=DELETE")
            conn.execute("PRAGMA mailq.journal_mode=DELETE")
            SQLITE.begin_write(conn)
            try:
                conn.execute("""CREATE TABLE account_runtime (
                    company_id TEXT NOT NULL, account_id TEXT NOT NULL,
                    owner_user_id TEXT NOT NULL,sender TEXT NOT NULL,
                    slot TEXT PRIMARY KEY,schema_version INTEGER NOT NULL)""")
                conn.execute("INSERT INTO account_runtime VALUES (?,?,?,?,?,?)",
                    ("LANJING",spec.account_id,spec.owner_user_id,
                     spec.sender,spec.slot,RUNTIME.SCHEMA_VERSION))
                conn.execute("""CREATE TABLE mailq.m673_queue_identity (
                    slot TEXT PRIMARY KEY,account_id TEXT NOT NULL,
                    owner_user_id TEXT NOT NULL,sender TEXT NOT NULL,
                    dispatch_enabled INTEGER NOT NULL DEFAULT 0
                      CHECK(dispatch_enabled=0),
                    schema_version INTEGER NOT NULL CHECK(schema_version=1))""")
                conn.execute("""INSERT INTO mailq.m673_queue_identity
                    VALUES (?,?,?,?,0,1)""",
                    (spec.slot,spec.account_id,spec.owner_user_id,spec.sender))
                conn.execute("""CREATE TABLE mailq.m673_held_jobs (
                    slot TEXT NOT NULL,job_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    PRIMARY KEY(slot,job_id),
                    CHECK(0))""")
                conn.execute("""CREATE TRIGGER mailq.m673_deny_insert
                    BEFORE INSERT ON m673_held_jobs
                    BEGIN SELECT RAISE(ABORT,'queue permanently held'); END""")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
    except (sqlite3.Error,OSError) as exc:
        raise QueueEnrollmentError(
            "Disabled storage initialization incomplete; review files") from exc
    finally:
        os.umask(mask)
    for path in (spec.control_path,spec.queue_path):
        if (path.is_symlink() or not path.is_file()
            or stat.S_IMODE(path.stat().st_mode)&0o077):
            raise QueueEnrollmentError("New storage file permissions unsafe")
    latest=AUDIT.inspect(spec)
    if latest["state"]!="disabled_empty" or latest["can_send"]:
        raise QueueEnrollmentError("Disabled storage failed final audit")
    return {"state":"disabled_empty","created":True,"can_send":False,
            "queue_jobs":0,"account_id":spec.account_id,"slot":spec.slot}


def enroll_unconfigured_disabled(spec):
    """One new employee: initialize a separate, permanently NON-SEND queue.

    Caller must have verified the formal staged identity separately; the
    storage still rejects symlinks, cross-account state and inherited mail
    secrets. No CRM record or live sender is changed here.
    """
    import multi_sales_mail_hub_credential_m662 as CREDENTIAL
    try:CREDENTIAL.validate_spec(spec)
    except CREDENTIAL.CredentialAuthError:
        raise QueueEnrollmentError("New mailbox identity invalid") from None
    if (spec.sender in (HUB.LEGACY_ALEX,HUB.IRIS)
        or RUNTIME._unsafe_path(spec.queue_path)
        or spec.control_path.parent != spec.queue_path.parent):
        raise QueueEnrollmentError("Cannot enroll an existing sender")
    root=spec.control_path.parent.parent
    folder=spec.control_path.parent
    for directory in (root.parent,root,folder):
        if directory.is_symlink():
            raise QueueEnrollmentError("Unsafe runtime directory")
        directory.mkdir(mode=0o700,exist_ok=True)
        if (directory.is_symlink() or
            stat.S_IMODE(directory.stat().st_mode)&0o077):
            raise QueueEnrollmentError("Runtime folder must be private")
    try:state=AUDIT.inspect(spec)
    except AUDIT.QueueAuditError:
        raise QueueEnrollmentError("Existing mailbox storage inconsistent") from None
    return _initialize_disabled(spec,state)


def forbid_send(*_args,**_kwargs):
    raise QueueEnrollmentError("This storage cannot dispatch email")
