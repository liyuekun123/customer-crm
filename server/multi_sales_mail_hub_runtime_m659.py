"""4193 account-isolated mailbox runtime / durable storage foundation.

One public loopback 4193 router, N immutable per-account runtime identities.
This control store has NO message payloads, SMTP/IMAP clients, schedulers or
outbound authority. In particular, it never changes the process-wide
MAIL_USER/MAIL_PASS/QUEUE_DB used by the existing Iris and Alex engines.

The only write API, provision_for_synthetic_test, is explicitly test-only.
The production 4193 route performs read-only inspection and never provisions
mailboxes, logs credentials or modifies existing production queues.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import sqlite3
import stat
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB

SCHEMA_VERSION=1
ROOT_NAME="mail_hub_4193"
METADATA="control.sqlite3"
# Never implicitly import the legacy Alex 4192 queue or Iris 4193 queue here.
QUEUE_FILE="isolated_outbox.sqlite3"
DOMAIN=b"lanjing.mailhub.4193.runtime-status.m659.v1"
PREFIX="/_internal/mailboxes/"
SUFFIX="/runtime"
NO_STORE=HUB.NO_STORE

class RuntimeIsolationError(ValueError):
    pass


@dataclass(frozen=True)
class RuntimeSpec:
    account_id:str
    owner_user_id:str
    sender:str
    slot:str
    control_path:Path
    queue_path:Path
    # A descriptor only.  No Keychain lookup and no credential is loaded.
    keychain_service:str
    keychain_account:str


def spec_for(data:dict, runtime_root:Path)->RuntimeSpec:
    """Derive an immutable namespace from a CURRENT, owner-scoped registry."""
    if (not data.get("ok") or data.get("hub_registered") is not True
        or data.get("company_id")!="LANJING"
        or not HUB.IDS.fullmatch(str(data.get("account_id") or ""))
        or not HUB.USERS.fullmatch(str(data.get("owner_user_id") or ""))):
        raise RuntimeIsolationError("Invalid formal mailbox registry")
    account_id=data["account_id"]
    sender=str(data.get("mailbox_id") or "").strip().lower()
    if (not sender or sender!=data.get("mailbox_id") or
        len(sender)>254 or sender.count("@")!=1):
        raise RuntimeIsolationError("Invalid immutable mailbox sender")
    slot=HUB._slot(account_id,sender)
    if not hmac.compare_digest(str(data.get("queue_slot") or ""),slot):
        raise RuntimeIsolationError("Account runtime slot identity mismatch")
    root=Path(runtime_root).absolute()
    folder=root/ROOT_NAME/slot
    return RuntimeSpec(
        account_id=account_id,owner_user_id=data["owner_user_id"],
        sender=sender,slot=slot,control_path=folder/METADATA,
        queue_path=folder/QUEUE_FILE,
        keychain_service="com.lanjing.crm.mailhub.4193."+slot[:32],
        keychain_account=sender)


def _unsafe_path(path:Path)->bool:
    # Never follow symlinks into legacy queues, another account's folder or a
    # network mount.  Inspection itself remains read-only.
    for item in (path,path.parent,path.parent.parent,path.parent.parent.parent):
        if item.is_symlink():
            return True
    return False


def _read_control(spec:RuntimeSpec)->str:
    path=spec.control_path
    if _unsafe_path(path):
        return "unsafe_path"
    if not path.exists():
        return "unprovisioned"
    try:
        if not path.is_file():
            return "unsafe_path"
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,
                                    timeout=2)) as conn:
            conn.execute("PRAGMA query_only=ON")
            if conn.execute("PRAGMA quick_check").fetchone()[0]!="ok":
                return "corrupt"
            matches=conn.execute("""SELECT company_id,account_id,owner_user_id,
                 sender,slot,schema_version FROM account_runtime LIMIT 2""").fetchall()
            if len(matches)!=1 or matches[0] != (
                    "LANJING",spec.account_id,spec.owner_user_id,spec.sender,
                    spec.slot,SCHEMA_VERSION):
                return "identity_conflict"
            queue=spec.queue_path
            if queue.is_symlink() or (queue.exists() and not queue.is_file()):
                return "unsafe_path"
            # The future isolated email job queue is not yet activated.
            return "provisioned_inactive"
    except (sqlite3.Error,OSError,ValueError):
        return "unreadable"


def inspect_runtime(database:Path,actor:str,account_id:str,runtime_root:Path,
                    *,iris_source_running:bool=False)->dict:
    data=HUB.inspect_readonly(database,actor,account_id,
                              iris_source_running=iris_source_running)
    spec=spec_for(data,runtime_root)
    control=_read_control(spec)
    return {"ok":True,"account_id":spec.account_id,
        "mailbox_id":spec.sender,"owner_user_id":spec.owner_user_id,
        "hub_port":4193,"runtime_slot":spec.slot,
        "runtime_state":control,
        "account_isolated":True,
        "legacy_4192_untouched":data["migration_required"],
        "iris_compatibility_mode":data["compatibility_mode"]=="iris_compatibility_worker",
        "worker_process_running":False,
        "credential_loaded":False,
        "credential_strategy":"separate_keychain_per_account",
        "queue_dispatch_enabled":False,"read_only":True,
        "outbound_enabled":False,"can_send":False,
        "smtp_actions":0,"imap_actions":0}


def provision_for_synthetic_test(spec:RuntimeSpec,*,test_mode:bool=False)->str:
    """Idempotent, race-safe metadata only. Refuse ANY real commissioning.

    Does not initialize a message queue, read Keychain, create SMTP sessions,
    or permit jobs. Isolated synthetic test fixture must set CRM_TEST_MODE.
    """
    if not (test_mode and os.environ.get("CRM_TEST_MODE")=="1"):
        raise RuntimeIsolationError("Runtime provisioning requires synthetic test mode")
    if _unsafe_path(spec.control_path):
        raise RuntimeIsolationError("Unsafe mailbox runtime path")
    # CRM_TEST_MODE alone must never permit writing into the real runtime.
    # Only an isolated operating-system temporary folder may be provisioned.
    tmp=Path(tempfile.gettempdir()).resolve()
    if tmp not in spec.control_path.resolve().parents:
        raise RuntimeIsolationError("Synthetic mailbox storage must live inside temporary directory")
    folder=spec.control_path.parent
    folder.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    folder.mkdir(mode=0o700,exist_ok=True)
    if _unsafe_path(spec.control_path):
        raise RuntimeIsolationError("Mailbox runtime path changed")
    if stat.S_IMODE(folder.stat().st_mode)&0o077:
        raise RuntimeIsolationError("Mailbox runtime directory is not private")
    # SQLite creates the file on first use. Never initialize an existing
    # account's control database with a different immutable identity.
    with sqlite3.connect(str(spec.control_path),timeout=20) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS account_runtime (
            company_id TEXT NOT NULL,account_id TEXT NOT NULL,
            owner_user_id TEXT NOT NULL,sender TEXT NOT NULL,
            slot TEXT NOT NULL PRIMARY KEY,schema_version INTEGER NOT NULL
        )""")
        rows=conn.execute("SELECT * FROM account_runtime LIMIT 2").fetchall()
        identity=("LANJING",spec.account_id,spec.owner_user_id,spec.sender,
                  spec.slot,SCHEMA_VERSION)
        if not rows:
            conn.execute("INSERT INTO account_runtime VALUES (?,?,?,?,?,?)",identity)
        elif rows!=[identity]:
            raise RuntimeIsolationError("Existing runtime identity conflict")
        conn.commit()
    os.chmod(spec.control_path,0o600)
    return _read_control(spec)


def forbid_outbound(*args,**kwargs):
    """No fake 'approved' flag can authorize mail before real worker release."""
    raise RuntimeIsolationError(
        "4193 generic mailbox worker is not commissioned for real delivery")


def target(account_id:str)->str:
    HUB.target(account_id)
    return PREFIX+account_id+SUFFIX


def _key(key:bytes|None)->bytes:
    # Distinct from M6-58 account-status HMAC even with identical base secret.
    master=HUB._key(key)
    return hmac.new(master,DOMAIN,hashlib.sha256).digest()


def _mac(path:str,actor:str,stamp:int,key:bytes)->str:
    if not path.startswith(PREFIX) or not path.endswith(SUFFIX):
        raise HUB.MailHubAuthError("Unknown runtime status path")
    account=path[len(PREFIX):-len(SUFFIX)]
    if path!=target(account) or not HUB.USERS.fullmatch(actor or ""):
        raise HUB.MailHubAuthError("Invalid runtime request")
    return hmac.new(key,("\n".join(("GET",path,actor,str(stamp)))).encode(),
                    hashlib.sha256).hexdigest()


def signed_headers(account_id:str,actor:str,*,timestamp=None,key=None)->dict:
    import time
    stamp=int(time.time()) if timestamp is None else int(timestamp)
    return {"x-lanjing-runtime-actor":actor,
            "x-lanjing-runtime-time":str(stamp),
            "x-lanjing-runtime-mac":_mac(target(account_id),actor,stamp,_key(key))}


def verify_headers(method:str,path:str,headers,*,now=None,key=None)->tuple[str,str]:
    import time
    if method!="GET" or not path.startswith(PREFIX) or not path.endswith(SUFFIX):
        raise HUB.MailHubAuthError("Account runtime status is signed GET-only")
    account=path[len(PREFIX):-len(SUFFIX)]
    if path!=target(account):
        raise HUB.MailHubAuthError("Invalid account runtime path")
    raw=str(headers.get("x-lanjing-runtime-time") or "")
    if not re.fullmatch(r"[0-9]{10,12}",raw):
        raise HUB.MailHubAuthError("Invalid request timestamp")
    stamp=int(raw)
    if abs((int(time.time()) if now is None else int(now))-stamp)>30:
        raise HUB.MailHubAuthError("Expired runtime assertion")
    actor=str(headers.get("x-lanjing-runtime-actor") or "")
    actual=str(headers.get("x-lanjing-runtime-mac") or "")
    if not hmac.compare_digest(actual,_mac(path,actor,stamp,_key(key))):
        raise HUB.MailHubAuthError("Runtime assertion rejected")
    return actor,account
