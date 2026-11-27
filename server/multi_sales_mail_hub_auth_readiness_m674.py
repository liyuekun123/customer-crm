"""M6-74 per-employee authorization and Keychain item METADATA only.

Production readiness inspection never reads a password, network mailbox,
SMTP client, IMAP session or any queued customer email. This is not an
authentication probe, and it never grants sending privileges.

The optional injected test-only auth runner exercises the existing M6-62
adapter with MOCK credentials and MOCK connections, not real mailboxes.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import multi_sales_mail_hub_credential_m662 as AUTH
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_queue_audit_m673 as QUEUE
import multi_sales_mail_hub_runtime_m659 as RUNTIME


class CredentialReadinessError(ValueError):
    pass


def prepared_spec(crm_database:Path, actor:str, account_id:str,
                  runtime_root:Path):
    """Resolve current owner, separate Keychain ref and disabled empty queue."""
    try:
        spec=AUTH.owner_spec(crm_database,actor,account_id,runtime_root)
        account=HUB.inspect_readonly(crm_database,actor,account_id)
        if (spec.sender==HUB.LEGACY_ALEX
            or not account["current_transport_is_4193"]
            or account["outbound_enabled"] is not False
            or account["can_send"] is not False):
            raise CredentialReadinessError("Account is not eligible")
        queue=QUEUE.inspect(spec)
        if queue["state"]!="disabled_empty" or queue["job_count"]!=0:
            raise CredentialReadinessError("Disabled private queue absent")
        if RUNTIME._read_control(spec)!="provisioned_inactive":
            raise CredentialReadinessError("Runtime not provisioned and locked")
    except (AUTH.CredentialAuthError,HUB.MailHubRegistryError,
            RUNTIME.RuntimeIsolationError,QUEUE.QueueAuditError) as exc:
        raise CredentialReadinessError("Account identity or queue unsafe") from None
    return spec


class KeychainMetadataReader:
    """Inspect ONLY metadata status of the per-account item.

    No '-w', no '-g', no password export, no stdout/stderr capture.
    Never fall back to Iris legacy Keychain item.
    """
    def __init__(self, *,runner=None,platform=None):
        self.runner=runner or subprocess.run
        self.platform=sys.platform if platform is None else platform

    def exists(self,spec)->bool:
        try:
            AUTH.validate_spec(spec)
        except AUTH.CredentialAuthError:
            raise CredentialReadinessError("Invalid account descriptor") from None
        if self.platform!="darwin":
            raise CredentialReadinessError("macOS Keychain required")
        args=["/usr/bin/security","find-generic-password",
              "-s",spec.keychain_service,"-a",spec.keychain_account]
        try:
            result=self.runner(args,stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL,
                               check=False,timeout=6)
        except (OSError,subprocess.SubprocessError):
            raise CredentialReadinessError("Keychain metadata not accessible") from None
        if result.returncode==0:
            return True
        if result.returncode==44:
            # Security framework errSecItemNotFound (exit code can also
            # represent errors on some versions); always fail closed.
            return False
        raise CredentialReadinessError("Keychain lookup failed or denied")


def inspect_metadata(crm_database:Path,actor:str,account_id:str,
                     runtime_root:Path,*,reader:KeychainMetadataReader)->dict:
    spec=prepared_spec(crm_database,actor,account_id,runtime_root)
    if not isinstance(reader,KeychainMetadataReader):
        raise CredentialReadinessError("Metadata-only Keychain reader required")
    present=reader.exists(spec)
    if prepared_spec(crm_database,actor,account_id,runtime_root)!=spec:
        raise CredentialReadinessError("Account changed during Keychain check")
    return {"account_id":spec.account_id,
            "owner_user_id":spec.owner_user_id,
            "mailbox_id":spec.sender,
            "slot":spec.slot,
            "keychain_service":spec.keychain_service,
            "keychain_item_exists":bool(present),
            "legacy_iris_credential_fallback":False,
            "keychain_password_read":False,
            "smtp_auth_tested":False,"imap_auth_tested":False,
            "credential_auth_verified":False,
            "private_queue_state":"disabled_empty",
            "outbound_enabled":False,"can_send":False,
            "smtp_messages_sent":0,"messages_fetched":0}


def mock_auth_only(crm_database:Path,actor:str,account_id:str,
                   runtime_root:Path,*,reader,connections)->dict:
    """Inject fake credentials and fake IMAP/SMTP for unit testing only.

    No production caller: live credentials must NEVER be passed into this
    method by a background CRM job or legacy 4193 Email MCP process.
    """
    spec=prepared_spec(crm_database,actor,account_id,runtime_root)
    if not spec.sender.endswith("@example.test"):
        raise CredentialReadinessError("Authentication rehearsal only on fake email")
    if os.environ.get("CRM_TEST_MODE")!="1":
        raise CredentialReadinessError("Explicit synthetic test mode required")
    # Merely setting CRM_TEST_MODE must never allow the genuine macOS
    # reader or live network transport to be injected into this rehearsal.
    if isinstance(reader,AUTH.KeychainReader) or isinstance(
            connections,AUTH.AuthOnlyConnections):
        raise CredentialReadinessError("Real credential/transport adapters forbidden in mock")
    # No Keychain fallback: reader is injected, and the old M6-62 flow
    # independently verifies current owner after auth.
    result=AUTH.inspect_only(crm_database,actor,account_id,runtime_root,
                             reader=reader,connections=connections)
    if prepared_spec(crm_database,actor,account_id,runtime_root)!=spec:
        raise CredentialReadinessError("Account changed after simulated auth")
    if (result.get("can_send") is not False or
        result.get("outbound_enabled") is not False or
        result.get("smtp_messages_sent")!=0 or
        result.get("messages_fetched")!=0):
        raise CredentialReadinessError("Injected auth attempted transport")
    return {**result,"test_only":True,"credential_cached":False,
            "queue_dispatch_enabled":False,"real_smtp_actions":0}


def forbid_outbound(*_args,**_kwargs):
    raise CredentialReadinessError("M6-74 auth readiness does not release SMTP")
