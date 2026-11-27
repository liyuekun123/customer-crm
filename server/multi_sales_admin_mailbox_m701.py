"""Admin-only credential readiness for *unconfigured* employee mailboxes.

No mailbox registry writes, no worker, no queued jobs, no SMTP or IMAP
actions. A staged new staff mailbox can be connected by its administrator
without first provisioning an M6-59 disabled sidecar.
"""
from __future__ import annotations

import os
import re
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_credential_m662 as CREDENTIAL
import multi_sales_mail_admin_m677 as CRED_STORE


class AdminMailboxError(ValueError):
    pass


def staged_spec(database:Path,root:Path,account_id:str,
                *,allow_enrolled:bool=False)->RUNTIME.RuntimeSpec:
    if not isinstance(account_id,str) or not HUB.IDS.fullmatch(account_id):
        raise AdminMailboxError("Unknown employee mailbox identity")
    source=Path(database)
    if not source.is_file() or source.is_symlink():
        raise AdminMailboxError("Formal CRM database unavailable")
    with closing(SQLITE.read_only(source.resolve(),timeout=7)) as db:
        db.execute("PRAGMA query_only=ON")
        rows=db.execute("""SELECT u.id,u.username,u.role,u.status,
             c.address_normalized,c.enabled,c.verification_status,
             b.permission,b.active,COALESCE(p.status,'unconfigured'),
             COALESCE(p.transport_key,'')
             FROM crm_users u JOIN user_channel_bindings b ON b.user_id=u.id
             JOIN channel_accounts c ON c.id=b.account_id
             LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
             WHERE c.id=? AND c.company_id='LANJING' AND c.channel='email'
             """,(account_id,)).fetchall()
        if len(rows)!=1:
            raise AdminMailboxError("Employee mailbox must have one owner")
        uid,username,role,status,email,enabled,verified,permission,active,transport,endpoint=rows[0]
        if (role!="sales" or status!="active" or email!=username or
            not re.fullmatch(r"[a-z0-9._%+-]+@lanjingchemical\.com",email or "") or
            email in (HUB.LEGACY_ALEX,HUB.IRIS) or
            enabled!=0 or verified!="unverified" or permission!="owner" or
            active!=0 or transport!="unconfigured" or endpoint):
            raise AdminMailboxError("Only newly registered, inactive senders may be configured")
        if db.execute("""SELECT 1 FROM email_outbox WHERE mailbox_account_id=?
                         LIMIT 1""",(account_id,)).fetchone():
            raise AdminMailboxError("Mailbox with business mail history cannot be staged again")
        if db.execute("""SELECT 1 FROM user_channel_bindings
            WHERE account_id=? AND user_id<>? LIMIT 1""",(account_id,uid)).fetchone():
            raise AdminMailboxError("Mailbox has ambiguous account bindings")
        if db.execute("""SELECT 1 FROM channel_accounts
            WHERE company_id='LANJING' AND channel='email'
              AND address_normalized=? AND id<>? LIMIT 1""",(email,account_id)).fetchone():
            raise AdminMailboxError("Mailbox identity already exists elsewhere")
    folder=Path(root).absolute()/RUNTIME.ROOT_NAME/HUB._slot(account_id,email)
    spec=RUNTIME.RuntimeSpec(
        account_id=account_id,owner_user_id=uid,sender=email,
        slot=HUB._slot(account_id,email),
        control_path=folder/RUNTIME.METADATA,queue_path=folder/RUNTIME.QUEUE_FILE,
        keychain_service=CREDENTIAL.KEYCHAIN_PREFIX+HUB._slot(account_id,email)[:32],
        keychain_account=email)
    try:CREDENTIAL.validate_spec(spec)
    except CREDENTIAL.CredentialAuthError:
        raise AdminMailboxError("Immutable credential namespace invalid") from None
    if spec.control_path.exists() or spec.queue_path.exists():
        if not allow_enrolled:
            raise AdminMailboxError("Mailbox runtime already exists; use separate commissioned flow")
        import multi_sales_mail_hub_queue_audit_m673 as AUDIT
        try:state=AUDIT.inspect(spec)
        except AUDIT.QueueAuditError:
            raise AdminMailboxError("Private mailbox storage inconsistent") from None
        if state["state"]!="disabled_empty":
            raise AdminMailboxError("Independent runtime must remain disabled and empty")
    return spec


def list_staged(database:Path,root:Path)->list[dict]:
    with closing(SQLITE.read_only(Path(database).resolve(),timeout=6)) as db:
        db.execute("PRAGMA query_only=ON")
        rows=db.execute("""SELECT c.id,u.username,u.display_name FROM crm_users u
            JOIN user_channel_bindings b ON b.user_id=u.id
            JOIN channel_accounts c ON c.id=b.account_id
            WHERE u.role='sales' AND u.status='active'
              AND c.company_id='LANJING' AND c.channel='email'
              AND c.enabled=0 AND c.verification_status='unverified'
            ORDER BY u.username LIMIT 100""").fetchall()
    items=[]
    for aid,email,name in rows:
        try:
            spec=staged_spec(database,root,aid,allow_enrolled=True)
            status=CRED_STORE.metadata_status(spec)
        except (AdminMailboxError,CRED_STORE.MailboxAdminRefused):
            continue
        items.append({"account_id":aid,"email":email,"name":name,
                      "credential":status,"mailbox_verified":False,
                      "crm_login_enabled":True,"inbound_enabled":False,
                      "outbound_enabled":False,"can_send":False,
                      "isolated_queue_ready":spec.queue_path.is_file()})
    return items
