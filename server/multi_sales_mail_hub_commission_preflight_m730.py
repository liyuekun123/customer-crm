"""M730 real dual-mailbox commissioning readiness (metadata-only, NO SMTP).

The legacy 4192 and Iris 4193 workers can hold their own credentials; those
are NOT a substitute for two separate future worker Keychain items.
This module checks only the presence of the future per-account item using
macOS 'security find-generic-password' WITHOUT -w or -g. Never reads/copies
password values, mail bodies, attachments, transport credentials, or mutates
the physical outbox/CRM. Readiness never grants permission to send.
"""
from __future__ import annotations

from pathlib import Path

import multi_sales_mail_hub_admission_m729 as ADMISSION
import multi_sales_mail_hub_smtp_contract_m728 as SMTP
import multi_sales_mail_hub_auth_readiness_m674 as AUTH_METADATA


class CommissionPreflightError(ValueError):
    pass


def inspect_one(database:Path,runtime_root:Path,actor:str,account_id:str,
                *,reader=None,physical_map=None,
                inspect_keychain_metadata:bool=False)->dict:
    """Read signed-owner-bound future credential slot, no secret access.

    Metadata can be inspected for Alex's *future* slot even though current
    physical transport is 4192 and channel_accounts.enabled is false.
    This is NOT M674's Iris-only SMTP authentication and not an exception
    to the enabled=0 dispatch prohibition.
    """
    try:
        descriptor=SMTP._contract(
            database,runtime_root,actor,account_id,
            physical_map=physical_map)
        admission=ADMISSION.inspect_account_readonly(
            database,runtime_root,actor,account_id,
            physical_map=physical_map)
        if (admission["can_send"] is not False
                or admission["approved_for_migration"] is not False
                or descriptor.account_id!=admission["account_id"]
                or descriptor.physical_port!=admission["original_physical_port"]):
            raise CommissionPreflightError("Pre-send baseline is inconsistent")
        exists=None
        if inspect_keychain_metadata:
            check=reader or AUTH_METADATA.KeychainMetadataReader()
            if not isinstance(check,AUTH_METADATA.KeychainMetadataReader):
                raise CommissionPreflightError("Only metadata reader is permitted")
            # A metadata-only query is never a password/authentication test.
            exists=check.exists(SMTP.RUNTIME.spec_for(
                SMTP.HUB.inspect_readonly(database,actor,account_id),
                runtime_root))
            after=SMTP._contract(database,runtime_root,actor,account_id,
                                 physical_map=physical_map)
            if after!=descriptor:
                raise CommissionPreflightError("Mailbox changed during metadata check")
        elif reader is not None:
            raise CommissionPreflightError("Reader supplied but metadata check disabled")
    except (SMTP.SMTPContractError,ADMISSION.AdmissionError,
            AUTH_METADATA.CredentialReadinessError,
            SMTP.HUB.MailHubRegistryError) as exc:
        raise CommissionPreflightError("Future mailbox metadata unavailable") from exc
    blockers=set(admission["migration_blockers"])
    if exists is None:
        blockers.add("future_keychain_item_metadata_not_checked")
    elif not exists:
        blockers.add("future_keychain_item_not_provisioned")
    else:
        # Keychain presence is deliberately NOT an SMTP auth check.
        blockers.add("future_keychain_password_not_authenticated")
    return {
        "ok":True,"account_id":account_id,
        "original_physical_port":descriptor.physical_port,
        "formal_mailbox_enabled":descriptor.formal_mailbox_enabled,
        "future_queue_state":descriptor.isolated_queue_state,
        "future_keychain_item_present":exists,
        "keychain_item_metadata_status":(
            "not_checked" if exists is None else
            "present" if exists else "absent"),
        "keychain_item_lookup_metadata_only":bool(inspect_keychain_metadata),
        "credential_value_read":False,
        "legacy_credential_fallback":False,
        "smtp_login_tested":False,
        "smtp_connections":0,
        "smtp_messages_sent":0,
        "old_physical_active_jobs":admission["legacy_active_jobs"],
        "old_physical_sent_unproven":admission["legacy_sent_unproven"],
        "old_formal_delivery_unconfirmed":
            admission["legacy_formal_delivery_unconfirmed"],
        "migration_blockers":sorted(blockers),
        "ready_to_switch":False,"can_send":False,
        "ready_to_stop_4192":False,
    }


def inspect_pair(database:Path,runtime_root:Path,
                 owners:tuple[tuple[str,str],...],*,reader=None,
                 physical_map=None,inspect_keychain_metadata:bool=False):
    if len(owners)!=2 or len(set(owners))!=2:
        raise CommissionPreflightError("Two distinct employees required")
    try:
        check=SMTP.inspect_pair_readonly(
            database,runtime_root,owners,physical_map=physical_map)
        if check["can_send"] is not False:
            raise CommissionPreflightError("New outbound is unexpectedly enabled")
        reports={
            account:inspect_one(database,runtime_root,owner,account,
                                reader=reader,physical_map=physical_map,
                                inspect_keychain_metadata=inspect_keychain_metadata)
            for owner,account in owners
        }
        if set(reports)!=set(check["accounts"]):
            raise CommissionPreflightError("Owner-account records changed")
    except SMTP.SMTPContractError as exc:
        raise CommissionPreflightError("Two isolated accounts not proven") from exc
    return {
        "ok":True,
        "accounts_checked":2,
        "distinct_future_keychain_namespaces":True,
        # Unknown is not absent. M731/M732 read-only runs deliberately do
        # NOT access the real macOS Keychain, and must not report that
        # future account items have been proven missing.
        "both_future_items_present":(
            None if any(
                r["future_keychain_item_present"] is None
                for r in reports.values())
            else all(
                r["future_keychain_item_present"] for r in reports.values())),
        "legacy_smtp_credentials_reused":False,
        "keychain_secret_values_read":False,
        "real_smtp_auth_attempts":0,
        "real_smtp_messages_sent":0,
        "business_database_writes":0,
        "physical_queue_writes":0,
        "ready_to_switch":False,
        "ready_to_stop_4192":False,
        "can_send":False,
        "accounts":reports,
    }
