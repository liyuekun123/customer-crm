"""M6-74: account-scoped, nonsecret credential readiness without mailbox access.

No password reading, mail protocol socket, Keychain write, enqueue or send.
The optional Keychain *metadata only* adapter is independently gated and
does not pass -w/-g to macOS security. A credential listing never implies
successful authentication or permission to send.
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import multi_sales_mail_hub_credential_m662 as CREDENTIAL
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_queue_audit_m673 as QUEUE
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_sidecar_m672 as SIDECAR

METADATA_GATE="LANJING_MAILHUB_M674_METADATA_ONLY_ALLOWED"


class ReadinessError(ValueError):
    pass


@dataclass(frozen=True)
class CredentialDescriptor:
    account_id:str
    owner_user_id:str
    sender:str
    slot:str
    service:str
    account:str


def descriptor(spec):
    try:
        CREDENTIAL.validate_spec(spec)
    except CREDENTIAL.CredentialAuthError:
        raise ReadinessError("Invalid per-employee credential binding") from None
    if spec.sender==HUB.LEGACY_ALEX:
        raise ReadinessError("Never reuse legacy Alex credential")
    return CredentialDescriptor(spec.account_id,spec.owner_user_id,
        spec.sender,spec.slot,spec.keychain_service,spec.keychain_account)


class MetadataOnlyReader:
    """macOS Keychain entry EXISTENCE check, never its secret value.

    Not invoked by any production sidecar. Requires an independently scoped
    operator action + opt-in. stdout/stderr discarded without inspection.
    Callers must not conflate status=present with correct password.
    """
    def __init__(self,*,runner=None,platform=None):
        self.runner=runner if runner is not None else subprocess.run
        self.platform=platform if platform is not None else sys.platform

    def exists(self,spec,*,confirmed=False):
        ref=descriptor(spec)
        if (not confirmed or os.environ.get(METADATA_GATE)!="1"
            or self.platform!="darwin"):
            raise ReadinessError("Metadata access is not commissioned")
        args=["/usr/bin/security","find-generic-password",
              "-s",ref.service,"-a",ref.account]
        # Absolutely no '-w' (password value) and no '-g' (secret details).
        try:
            result=self.runner(args,check=False,capture_output=True,
                               timeout=8)
        except (OSError,subprocess.SubprocessError):
            raise ReadinessError("Keychain metadata not readable") from None
        # Ignore all process output; macOS may include sensitive attributes.
        if result.returncode not in (0,44):
            raise ReadinessError("Keychain metadata lookup failed")
        return result.returncode==0


def inspect_readonly(crm_db:Path,root:Path,actor:str,account_id:str,
                     *,sidecar_max_age=25)->dict:
    """Inspect formal owner, disabled queue and running sidecar, no secrets."""
    try:
        info=HUB.inspect_readonly(crm_db,actor,account_id)
        spec=RUNTIME.spec_for(info,root)
        ref=descriptor(spec)
        queue=QUEUE.inspect(spec)
    except (HUB.MailHubRegistryError,RUNTIME.RuntimeIsolationError,
            ReadinessError,QUEUE.QueueAuditError):
        raise ReadinessError("Mailbox ownership or isolated queue invalid") from None
    if (not info["current_transport_is_4193"]
        or info["outbound_enabled"] is not False
        or queue["state"]!="disabled_empty"
        or RUNTIME._read_control(spec)!="provisioned_inactive"):
        raise ReadinessError("Mailbox has no disabled isolated queue")
    path=SIDECAR.status_path(spec)
    if (path.is_symlink() or not path.is_file()
        or stat.S_IMODE(path.stat().st_mode)&0o077):
        raise ReadinessError("Private sidecar status unsafe")
    try:
        status=json.loads(path.read_text(encoding="utf-8"))
        delta=int(time.time())-int(status["last_checked_unix"])
    except (OSError,ValueError,KeyError,TypeError):
        raise ReadinessError("Sidecar status unreadable") from None
    if (not 0<=delta<=sidecar_max_age
        or status.get("owner_user_id")!=actor
        or status.get("account_id")!=account_id
        or status.get("mailbox_id")!=spec.sender
        or status.get("slot")!=spec.slot
        or status.get("owner_verified") is not True
        or status.get("queue_state")!="disabled_empty"
        or status.get("queue_present") is not True
        or status.get("queue_job_count")!=0
        or status.get("can_send") is not False
        or status.get("outbound_enabled") is not False
        or status.get("credential_loaded") is not False):
        raise ReadinessError("Sidecar is not bound to this disabled account")
    return {"ok":True,"account_id":ref.account_id,
        "owner_user_id":ref.owner_user_id,"mailbox_id":ref.sender,
        "slot":ref.slot,
        "credential_reference":{"service":ref.service,"account":ref.account},
        "per_account_binding_valid":True,
        "legacy_shared_credential_reused":False,
        "keychain_metadata":"not_checked",
        "credential_available":"not_verified",
        "imap_authentication":"not_tested",
        "smtp_authentication":"not_tested",
        "queue_state":"disabled_empty","queue_jobs":0,
        "sidecar_age_seconds":delta,
        "credential_loaded":False,"outbound_enabled":False,
        "can_send":False,"smtp_messages_sent":0,"imap_messages_fetched":0,
        "business_data_writes":0}


def reject_real_delivery(*_args,**_kwargs):
    raise ReadinessError("M6-74 is authentication readiness only")
