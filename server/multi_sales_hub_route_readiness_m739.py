"""M739 CRM-vault-backed *shadow* route binding and old-queue cutover audit.

This replaces the obsolete Keychain-only readiness assumption, but DOES NOT
commission a dispatcher. It inspects metadata about the private CRM AES-GCM
vault WITHOUT opening/decrypting the actual credential, and combines current
formal mailbox ownership with two read-only legacy queue snapshots.

A stored SMTP secret or past successful AUTH-only UI result is not a durable
authentication attestation; a shadow route is never a delivery authorization.
Nothing here enqueues, reserves, retries, sends, moves jobs, or stops 4192.
"""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

import multi_sales_mail_hub_cutover_fence_m731 as FENCE
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_smtp_contract_m728 as CONTRACT
import multi_sales_smtp_settings_m736 as SETTINGS
import multi_sales_smtp_vault_m737 as VAULT


class RouteReadinessRefused(ValueError):
    pass


@dataclass(frozen=True)
class ShadowRoute:
    account_id: str
    owner_user_id: str
    sender: str
    slot: str
    original_physical_port: int
    private_queue: Path


def bind_readonly(db:Path,root:Path,actor:str,account:str,
                  *,physical_map=None)->ShadowRoute:
    """Select an owner via current formal CRM, never by untrusted From."""
    try:
        record=CONTRACT._contract(
            db,root,actor,account,physical_map=physical_map)
        spec=RUNTIME.spec_for(HUB.inspect_readonly(db,actor,account),root)
        if (record.account_id!=spec.account_id
                or record.actor!=spec.owner_user_id
                or record.sender!=spec.sender
                or record.slot!=spec.slot
                or record.queue_path!=spec.queue_path):
            raise RouteReadinessRefused("Formal/private route mismatch")
        if record.physical_port not in (4192,4193):
            raise RouteReadinessRefused("Unknown physical sender")
    except (CONTRACT.SMTPContractError,HUB.MailHubRegistryError,
            RUNTIME.RuntimeIsolationError):
        raise RouteReadinessRefused("Owner-bound route not verifiable") from None
    return ShadowRoute(record.account_id,record.actor,record.sender,
                       record.slot,record.physical_port,record.queue_path)


def _profile_metadata(root:Path,route:ShadowRoute,
                      *,metadata_only:bool=False)->dict:
    """Only path/fields/size/key metadata, NEVER master key or password."""
    # A formal owner must be revalidated when resolving this reference.
    reg={"ok":True,"company_id":"LANJING","account_id":route.account_id,
         "owner_user_id":route.owner_user_id,"mailbox_id":route.sender,
         "queue_slot":route.slot,"hub_registered":True}
    spec=RUNTIME.spec_for(reg,root)
    if spec.queue_path!=route.private_queue:
        raise RouteReadinessRefused("Private queue path changed")
    try:
        folder,path=SETTINGS._location(root,spec)
        if not path.exists():
            state="not_configured"
        elif metadata_only:
            # Production audit avoids even opening the ciphertext container.
            state="encrypted_file_present_unverified"
        else:
            data=SETTINGS._load(root,spec)
            # Only the shape and binding of the sealed blob are checked.
            # No secret/key bytes or decrypted values are inspected.
            sealed=(data.get("vault_version")==1
                    and isinstance(data.get("vault_nonce"),str)
                    and isinstance(data.get("vault_ciphertext"),str)
                    and len(data["vault_nonce"])==16
                    and 24<=len(data["vault_ciphertext"])<=5600)
            state="encrypted_profile_present" if sealed else "profile_invalid"
        keypath=VAULT._key_file(create=False)
        if keypath.is_symlink():
            key_status="unsafe"
        elif keypath.is_file():
            info=keypath.stat()
            key_status=("private_key_file_present"
                        if (stat.S_IMODE(info.st_mode)&0o077)==0
                        and info.st_uid==os.getuid()
                        and info.st_size==32 else "unsafe")
        else:
            key_status="missing"
    except (SETTINGS.SMTPSettingsRefused,VAULT.VaultUnavailable,
            RUNTIME.RuntimeIsolationError,OSError,ValueError,TypeError):
        state="unavailable"
        key_status="unavailable"
    return {
        "encrypted_profile_metadata":state,
        "separate_master_key_metadata":key_status,
        "profile_ciphertext_returned":False,
        "master_key_bytes_read":False,
        "smtp_password_read":False,
        "smtp_auth_session_proof_persisted":False,
        "smtp_login_tested_by_audit":False,
    }


def strict_shadow_sender(route:ShadowRoute,*,account_id:str,owner_user_id:str,
                         sender:str,queue_slot:str)->dict:
    """A frozen sender identity check; not CRM approval or SMTP grant."""
    if (not isinstance(route,ShadowRoute)
            or route.account_id!=account_id
            or route.owner_user_id!=owner_user_id
            or route.sender!=sender
            or route.slot!=queue_slot):
        raise RouteReadinessRefused("Frozen outbound sender identity mismatch")
    return {
        "ok":True,"account_id":route.account_id,
        "owner_identity_exact":True,"sender_identity_exact":True,
        "private_queue_slot_exact":True,
        "human_approval_checked":False,
        "mime_and_attachments_verified":False,
        "recipient_local_hours_checked":False,
        "cross_ledger_submit_reserved":False,
        "smtp_messages_sent":0,"can_send":False,
    }


def inspect_pair(db:Path,root:Path,
                 bindings:tuple[tuple[str,str],...],
                 *,physical_map=None,metadata_only:bool=False)->dict:
    """Prepare two routing descriptors and refresh M731 legacy blockers."""
    if (len(bindings)!=2 or len(set(bindings))!=2
            or len({x[0] for x in bindings})!=2
            or len({x[1] for x in bindings})!=2):
        raise RouteReadinessRefused("Exactly two distinct owner bindings required")
    routes=[bind_readonly(db,root,actor,account,
                          physical_map=physical_map)
            for actor,account in bindings]
    if (len({r.slot for r in routes})!=2 or
            len({r.sender for r in routes})!=2 or
            len({r.private_queue for r in routes})!=2):
        raise RouteReadinessRefused("Two employee routes are not isolated")
    try:
        fence=FENCE.inspect_twice(
            db,root,bindings,physical_map=physical_map)
    except FENCE.CutoverFenceError:
        raise RouteReadinessRefused("Legacy ledger cutover audit unavailable") from None
    if fence["can_execute_cutover"] is not False:
        raise RouteReadinessRefused("Legacy cutover unexpectedly enabled")
    accounts={}
    for route in routes:
        old=fence["accounts"][route.account_id]
        sealed=_profile_metadata(root,route,metadata_only=metadata_only)
        blockers=set(old["cutover_blockers"])
        if sealed["encrypted_profile_metadata"]!="encrypted_profile_present":
            blockers.add("crm_encrypted_smtp_profile_unverified")
        if sealed["separate_master_key_metadata"]!="private_key_file_present":
            blockers.add("crm_vault_master_key_not_available")
        blockers.update((
            "smtp_auth_owner_revision_attestation_not_durable",
            "live_4193_two_owner_dispatcher_not_commissioned",
            "new_worker_human_approval_mime_attachments_not_certified",
            "new_worker_recipient_local_hours_not_certified",
            "cross_ledger_one_shot_reservation_not_commissioned",
            "legacy_4192_writer_exclusion_not_acquired",
        ))
        accounts[route.account_id]={
            "account_id":route.account_id,
            "owner_user_id":route.owner_user_id,
            "mailbox":route.sender,
            "original_physical_port":route.original_physical_port,
            "future_route_slot":route.slot,
            "legacy_physical_in_flight":old["latest"]["physical_in_flight"],
            "legacy_sent_unproven":max(
                0,old["latest"]["physical_sent"]-
                  old["latest"]["history_exact_sent"]),
            **sealed,
            "migration_blockers":sorted(blockers),
            "route_shadow_only":True,
            "legacy_4192_untouched":True,
            "credential_loaded":False,
            "can_send":False,
        }
    return {
        "ok":True,
        "mode":"crm_encrypted_vault_dual_owner_shadow",
        "accounts_checked":2,
        "strict_identity_separation":True,
        "both_routes_present":True,
        "credential_storage":"crm_encrypted_vault",
        "profile_blob_opened_for_diagnostic":False if metadata_only else None,
        "legacy_snapshots_stable":fence["observations_stable"],
        "legacy_sender_exclusion_acquired":False,
        "physical_4192_retired":False,
        "business_database_writes":0,
        "old_queue_writes":0,
        "new_queue_writes":0,
        "smtp_auth_attempted":False,
        "smtp_messages_sent":0,
        "live_dispatcher_commissioned":False,
        "can_switch_transport":False,
        "can_send":False,
        "accounts":accounts,
    }


def live_send_forbidden(*_args,**_kwargs):
    raise RouteReadinessRefused(
        "M739 is a shadow routing contract, not a physical mail worker")
