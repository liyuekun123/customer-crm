"""Administrator-owned read-only commissioning of a new employee IMAP worker.

The pre-existing M6-96 generic per-employee launchd worker does all IMAP.
No SMTP dispatcher exists here. The queue is physically non-dispatchable.
Operation is explicit and reconciles failed launchd bootstrap back to a
disabled CRM binding, never steals Alex/Iris services or credentials.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
import uuid
from pathlib import Path

import multi_sales_admin_mailbox_m701 as SETUP
import multi_sales_mail_hub_queue_init_m673 as QUEUE
import multi_sales_mail_hub_queue_audit_m673 as AUDIT
import multi_sales_employee_imap_m696 as IMAP


class WorkerSetupError(ValueError):
    pass


def _manager():
    src=Path(__file__).resolve().parents[1]/"scripts/employee_imap_service_m696.py"
    spec=importlib.util.spec_from_file_location("lanjing_employee_imap_manager_m703",src)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _audit(db,actor,subject,account,event,details):
    db.execute("""INSERT INTO crm_sales_onboarding_audit
        (id,actor_user_id,subject_user_id,mailbox_account_id,event_type,details_json)
        VALUES(?,?,?,?,?,?)""",
        (uuid.uuid4().hex,actor,subject,account,event,
         json.dumps(details,ensure_ascii=False,sort_keys=True)))


def _set_binding(db,account,owner,*,admin_actor,active):
    with closing(SQLITE.open_connection(db,mode="rw",timeout=20,foreign_keys=True)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        SQLITE.begin_write(conn)
        row=conn.execute("""SELECT u.status,c.enabled,c.verification_status,
            b.active,p.status,p.transport_key FROM crm_users u
            JOIN user_channel_bindings b ON b.user_id=u.id
            JOIN channel_accounts c ON c.id=b.account_id
            JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
            WHERE b.user_id=? AND b.account_id=? AND b.permission='owner'
              AND u.role='sales' AND c.company_id='LANJING'""",
            (owner,account)).fetchall()
        if (len(row)!=1 or row[0][0]!="active" or row[0][1]!=0
            or row[0][2]!="unverified" or row[0][3]!=int(not active)
            or row[0][4]!="unconfigured" or row[0][5]):
            raise WorkerSetupError("Mailbox identity changed during worker preparation")
        conn.execute("""UPDATE user_channel_bindings SET active=?
                        WHERE user_id=? AND account_id=?""",
                     (int(active),owner,account))
        _audit(conn,admin_actor,owner,account,
            "m703_readonly_worker_preparing" if active else
            "m703_readonly_worker_prepare_rolled_back",
            {"sender_enabled":False,"outbound_enabled":False})
        conn.commit()


def connect_readonly(crm_db:Path,runtime_root:Path,agents_dir:Path,
                     account_id:str,*,admin_actor:str,auth_verified:bool,
                     manager=None)->dict:
    if admin_actor!="usr_alex" or not auth_verified:
        raise WorkerSetupError("Live IMAP and SMTP AUTH-only checks required")
    # The caller's signed administrator session grants the explicit action,
    # but these checks still bind to one exact formal sales employee.
    initial=SETUP.staged_spec(crm_db,runtime_root,account_id,
                              allow_enrolled=True)
    if initial.sender in ("alex@lanjingchemical.com","iris@lanjingchemical.com"):
        raise WorkerSetupError("Current senders must not be migrated")
    try:
        QUEUE.enroll_unconfigured_disabled(initial)
        state=AUDIT.inspect(initial)
    except (QUEUE.QueueEnrollmentError,AUDIT.QueueAuditError):
        raise WorkerSetupError("Independent disabled queue failed integrity check") from None
    if state["state"]!="disabled_empty" or state["job_count"]!=0:
        raise WorkerSetupError("Only an empty permanently disabled queue may be commissioned")
    if SETUP.staged_spec(crm_db,runtime_root,account_id,
                         allow_enrolled=True)!=initial:
        raise WorkerSetupError("Mailbox changed during queue initialization")
    service=manager or _manager()
    installed=False
    rolled_back=False
    try:
        _set_binding(crm_db,account_id,initial.owner_user_id,
                     admin_actor=admin_actor,active=True)
        planned=service.plan(crm_db,initial.sender,agents_dir)
        if (planned["account_id"]!=account_id or
            planned["user_id"]!=initial.owner_user_id or
            planned["email"]!=initial.sender or
            planned["port"] not in IMAP.ALLOWED_PORTS or
            planned["outbound_enabled"] is not False):
            raise WorkerSetupError("Worker plan not bound to exact employee")
        launched=service.install(planned)
        installed=True
        if (launched.get("installed") is not True
            or launched.get("outbound_enabled") is not False
            or launched.get("port")!=planned["port"]):
            raise WorkerSetupError("Read-only worker launch not verified")
        endpoint=f"http://127.0.0.1:{planned['port']}"
        with closing(SQLITE.open_connection(crm_db,mode="rw",timeout=20,foreign_keys=True)) as conn, conn:
            conn.execute("PRAGMA foreign_keys=ON")
            SQLITE.begin_write(conn)
            row=conn.execute("""SELECT u.status,c.enabled,c.verification_status,
                b.active,p.status,p.transport_key FROM crm_users u
                JOIN user_channel_bindings b ON b.user_id=u.id
                JOIN channel_accounts c ON c.id=b.account_id
                JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
                WHERE b.user_id=? AND b.account_id=?""",
                (initial.owner_user_id,account_id)).fetchone()
            if tuple(row or ())!=("active",0,"unverified",1,"unconfigured",None):
                raise WorkerSetupError("Mailbox changed after worker health check")
            collision=conn.execute("""SELECT 1 FROM mailbox_transport_profiles
               WHERE transport_key IN (?,?) AND mailbox_account_id<>? LIMIT 1""",
               (endpoint,f"http://localhost:{planned['port']}",account_id)).fetchone()
            if collision:raise WorkerSetupError("Worker endpoint already assigned")
            conn.execute("""UPDATE channel_accounts SET verification_status='verified',
                enabled=0,health_status='healthy' WHERE id=?""",(account_id,))
            conn.execute("""UPDATE mailbox_transport_profiles SET status='ready',
                transport_key=?,version=version+1 WHERE mailbox_account_id=?""",
                (endpoint,account_id))
            _audit(conn,admin_actor,initial.owner_user_id,account_id,
                "m703_readonly_worker_connected",
                {"bridge_port":planned["port"],"outbound_enabled":False})
            conn.commit()
        return {"ok":True,"mailbox":initial.sender,
                "bridge_port":planned["port"],"inbound_ready":True,
                "queue_state":"disabled_empty","outbound_enabled":False,
                "can_send":False,"imap_headers_only":True}
    except Exception as exc:
        if installed:
            try:
                service.uninstall(crm_db,initial.sender,agents_dir)
            except Exception:
                # The still-running read-only worker is NOT falsely reported
                # as rolled back; preserve registration for operator review.
                raise WorkerSetupError("Worker cleanup blocked; administrator review required") from None
        try:
            _set_binding(crm_db,account_id,initial.owner_user_id,
                         admin_actor=admin_actor,active=False)
            rolled_back=True
        except (sqlite3.Error,WorkerSetupError):
            pass
        raise WorkerSetupError("Independent read-only worker setup failed"+
              ("" if rolled_back else "; binding review required")) from None
