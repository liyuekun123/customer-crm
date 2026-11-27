"""M6-75 fail-closed admission for *separate* employee email authentication.

M6-73's private durable queue must remain EMPTY and DISABLED. The only
real-world check used by this phase is a Keychain item *metadata* lookup;
real password access and TLS AUTH require separate, explicit commissioning.
No credential migration from legacy Iris/Alex, no mail sending or fetching.
"""
from __future__ import annotations

import os
from pathlib import Path

import multi_sales_mail_hub_auth_m662 as LEGACY_AUTH
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_readiness_m674 as READINESS
import multi_sales_mail_hub_runtime_m659 as RUNTIME

AUTH_ONLY_GATE="LANJING_MAILHUB_M675_AUTH_ONLY_APPROVED"


class AdmissionRefused(ValueError):
    pass


def account_spec(crm_db:Path,runtime_root:Path,owner:str,account:str):
    """Independent owner/route/private-queue/sidecar verification."""
    try:
        record=READINESS.inspect_readonly(crm_db,runtime_root,owner,account)
        info=HUB.inspect_readonly(crm_db,owner,account)
        spec=RUNTIME.spec_for(info,runtime_root)
        LEGACY_AUTH.descriptor(spec)
    except (READINESS.ReadinessError,LEGACY_AUTH.AuthDiagnosticError,
            HUB.MailHubRegistryError,RUNTIME.RuntimeIsolationError):
        raise AdmissionRefused("Independent mailbox cannot be authenticated") from None
    if (record["queue_jobs"]!=0 or record["queue_state"]!="disabled_empty"
        or record["can_send"] is not False
        or spec.keychain_account!=spec.sender
        or spec.sender==HUB.LEGACY_ALEX):
        raise AdmissionRefused("Independent mailbox is not safe for AUTH-only")
    return spec


def inspect_metadata_only(crm_db:Path,runtime_root:Path,owner:str,
                          account:str,*,metadata_reader,confirmed=False):
    """No password read. Output never implies password/certificate validity.

    The caller must explicitly confirm metadata access; the reader has its
    own independent gate. Owner and disabled queue are rechecked after.
    """
    spec=account_spec(crm_db,runtime_root,owner,account)
    if not confirmed:
        raise AdmissionRefused("Keychain item check requires confirmation")
    try:
        exists=metadata_reader.exists(spec,confirmed=True)
    except READINESS.ReadinessError:
        raise AdmissionRefused("Keychain metadata status unavailable") from None
    after=account_spec(crm_db,runtime_root,owner,account)
    if after!=spec:
        raise AdmissionRefused("Mailbox identity changed during metadata check")
    if type(exists) is not bool:
        raise AdmissionRefused("Keychain metadata reader returned invalid status")
    return {"account_id":spec.account_id,"mailbox_id":spec.sender,
        "keychain_metadata":"present" if exists else "missing",
        "credential_available":"not_authenticated" if exists else "missing",
        "imap_authenticated":False,"smtp_authenticated":False,
        "auth_attempted":False,"password_read":False,
        "queue_state":"disabled_empty","queue_jobs":0,
        "outbound_enabled":False,"can_send":False,
        "real_mail_actions":0}


def verify_auth_only_in_short_lived_process(crm_db:Path,runtime_root:Path,
            owner:str,account:str,*,confirmed=False,metadata_reader=None,
            password_reader=None,auth_factory=None):
    """Explicitly gated AUTH-only entrypoint for an isolated local process.

    Nothing here authorizes delivery. Metadata absence MUST prevent even
    attempting the secret read or opening a network connection. The caller
    supplies a secret reader and protocol factory; never falls back to
    existing legacy Iris credentials.
    """
    if (not confirmed or os.environ.get(AUTH_ONLY_GATE)!="1"):
        raise AdmissionRefused("Real AUTH-only diagnostic not commissioned")
    if (metadata_reader is None or password_reader is None
        or auth_factory is None):
        raise AdmissionRefused("Dedicated per-account diagnostic required")
    spec=account_spec(crm_db,runtime_root,owner,account)
    status=inspect_metadata_only(crm_db,runtime_root,owner,account,
                                 metadata_reader=metadata_reader,
                                 confirmed=True)
    if status["keychain_metadata"]!="present":
        raise AdmissionRefused("Dedicated Keychain item not provisioned")
    def still_owned(candidate):
        if account_spec(crm_db,runtime_root,owner,account)!=candidate:
            raise AdmissionRefused("Account revoked during AUTH")
    try:
        result=LEGACY_AUTH.verify_auth_only(
            spec,password_reader,auth_factory,confirmed=True,
            account_check=still_owned)
    except Exception:
        # A reader, network library or test-injected backend may throw an
        # exception containing all or part of a credential. Never propagate
        # that diagnostic through the user-visible or worker process seam.
        raise AdmissionRefused("AUTH-only diagnostic unsuccessful") from None
    # The existing probe performs only IMAP LOGIN/LIST and SMTP AUTH/NOOP,
    # and rechecks formal owner before returning.
    return {**result,"auth_attempted":True,
            "mail_sent":False,"mail_read":False,
            "send_authorized":False,"outbound_enabled":False,
            "can_send":False,"queue_jobs":0}
