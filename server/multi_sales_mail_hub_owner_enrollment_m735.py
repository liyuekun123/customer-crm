"""M735: owner-scoped FUTURE 4193 Keychain slot admission for Alex and Iris.

This only builds a safe, unique Keychain reference. It does not read a
password or write to Keychain, CRM, IMAP, SMTP, or any physical queue.
Unlike M675's Iris-only credential contract it permits a *future* Alex
slot while his current 4192 service remains authoritative. It is not a
send grant and never changes channel_accounts.enabled.
"""
from __future__ import annotations

from pathlib import Path

import multi_sales_mail_hub_smtp_contract_m728 as SMTP
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_credential_m662 as CREDENTIAL


class FutureEnrollmentRefused(ValueError):
    pass


def resolve_future_spec(db:Path,root:Path,actor:str,account:str,
                        *,physical_map=None)->RUNTIME.RuntimeSpec:
    """Authorize current unique owner without legacy account exclusions."""
    try:
        contract=SMTP._contract(
            db,root,actor,account,physical_map=physical_map)
        registry=HUB.inspect_readonly(db,actor,account)
        spec=RUNTIME.spec_for(registry,root)
        CREDENTIAL.validate_spec(spec)
        if (contract.account_id!=spec.account_id
                or contract.actor!=spec.owner_user_id
                or contract.sender!=spec.sender
                or contract.keychain_service!=spec.keychain_service
                or contract.keychain_account!=spec.keychain_account
                or contract.queue_path!=spec.queue_path
                or contract.isolated_queue_state not in ("absent","disabled_empty")
                or contract.physical_port not in (4192,4193)):
            raise FutureEnrollmentRefused("Future credential scope inconsistent")
        # Pure entitlement to create a separate reference, NOT authority
        # to use a legacy password or enable outbound. Username aliases
        # and sales/admin roles share exactly the same owner-binding rule.
        return spec
    except (SMTP.SMTPContractError,HUB.MailHubRegistryError,
            RUNTIME.RuntimeIsolationError,CREDENTIAL.CredentialAuthError) as exc:
        raise FutureEnrollmentRefused("Future credential identity unavailable") from exc


def planned_enrollment(db:Path,root:Path,actor:str,account:str,
                       *,physical_map=None)->dict:
    """Safe production plan; no macOS Keychain call or worker launch."""
    spec=resolve_future_spec(db,root,actor,account,
                             physical_map=physical_map)
    return {
        "ok":True,"account_id":spec.account_id,
        "mailbox":spec.sender,
        "future_keychain_namespace_unique":True,
        "keychain_password_state":"not_checked",
        "keychain_write_attempted":False,
        "legacy_credential_reused":False,
        "original_transport_unmodified":True,
        "requires_human_local_terminal":True,
        "formal_mailbox_enable_state_unchanged":True,
        "real_smtp_auth_tested":False,
        "real_smtp_messages_sent":0,
        "can_send":False,"can_retire_4192":False,
    }


def safe_native_prompt_args(spec:RUNTIME.RuntimeSpec)->list[str]:
    """Construct a secret-free command for macOS' own interactive prompt.

    Never include the secret in argv, env, Python input or a pipe. -w is
    deliberately the last argument, with NO value. -U is excluded so an
    existing item cannot be silently overwritten by this onboarding.
    """
    try:CREDENTIAL.validate_spec(spec)
    except CREDENTIAL.CredentialAuthError:
        raise FutureEnrollmentRefused("Untrusted Keychain scope") from None
    if (spec.keychain_service in (
                "com.lanjing.crm.email.iris","com.luoke.crm.gateway")
            or not spec.keychain_service.startswith(CREDENTIAL.KEYCHAIN_PREFIX)):
        raise FutureEnrollmentRefused("Legacy secret namespace forbidden")
    return [
        "/usr/bin/security","add-generic-password",
        "-a",spec.keychain_account,"-s",spec.keychain_service,
        "-l","Lanjing future independent employee SMTP "+spec.sender,
        "-T","","-w",
    ]


def require_fresh_same_owner(db:Path,root:Path,actor:str,account:str,
                             original:RUNTIME.RuntimeSpec,
                             *,physical_map=None)->None:
    updated=resolve_future_spec(db,root,actor,account,
                                physical_map=physical_map)
    if updated!=original:
        raise FutureEnrollmentRefused("Mailbox owner changed during enrollment")


def forbid_future_send(*_args,**_kwargs):
    raise FutureEnrollmentRefused("M735 creates future references only; no SMTP")
