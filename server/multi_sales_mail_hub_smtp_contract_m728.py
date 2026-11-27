"""M728 real-account independent SMTP identity contract (no credentials).

This is a per-mailbox *future* SMTP worker admission plan. It reads the
current formal owner binding and derives uniquely namespaced credential
references; DOES NOT look up those secrets, open a connection, send mail,
copy a queue or create an isolated worker. The old physical 4192 Alex
sender is not available through the new 4193 credential namespace.

The optional fictional-only SMTP authentication exercise uses M661's
FakeSMTPConnection and synthetic secrets, never sockets or real Keychain.
"""
from __future__ import annotations

import hashlib
import hmac
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_credential_m662 as CREDENTIAL
import multi_sales_mail_hub_outbound_m723 as OUTBOUND
import multi_sales_mail_hub_queue_audit_m673 as QUEUE
import multi_sales_mail_hub_transport_m661 as FAKE


class SMTPContractError(ValueError):
    pass


@dataclass(frozen=True)
class IdentityContract:
    account_id:str
    actor:str
    sender:str
    physical_port:int
    slot:str
    queue_path:Path
    keychain_service:str
    keychain_account:str
    isolated_queue_state:str
    formal_mailbox_enabled:bool


def _contract(db:Path,runtime_root:Path,actor:str,account_id:str,
              *,physical_map=None)->IdentityContract:
    mapping=OUTBOUND.PHYSICAL_QUEUES if physical_map is None else physical_map
    try:
        registry=HUB.inspect_readonly(db,actor,account_id)
        spec=RUNTIME.spec_for(registry,runtime_root)
        CREDENTIAL.validate_spec(spec)
        endpoint=mapping.get(spec.sender)
        if endpoint is None or endpoint[0] not in (4192,4193):
            raise SMTPContractError("Physical account not registered")
        port,legacy_queue=endpoint
        # For owner authorization and transport endpoint, read exact formal
        # profile. Do not trust the future hub shadow status as a send grant.
        with closing(SQLITE.read_only(Path(db).resolve(),timeout=5)) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            formal=HUB._mailbox(conn,actor,account_id)
            if (formal["email"]!=spec.sender
                or formal["transport_key"]!=f"http://127.0.0.1:{port}"
                or formal["transport_status"]!="ready"
                or formal["verification_status"]!="verified"
                or formal["enabled"] not in (0,1)):
                raise SMTPContractError("Original physical identity mismatch")
        if (RUNTIME._unsafe_path(spec.queue_path)
                or RUNTIME._unsafe_path(spec.control_path)
                or spec.queue_path.resolve()==Path(legacy_queue).resolve()
                or spec.control_path.resolve()==Path(legacy_queue).resolve()):
            raise SMTPContractError("Legacy mailbox queue is not isolated")
        state=RUNTIME._read_control(spec)
        if state not in ("unprovisioned","provisioned_inactive"):
            raise SMTPContractError("Runtime identity conflicts with formal owner")
        if (state=="unprovisioned"
                and (spec.queue_path.exists() or spec.control_path.exists())):
            raise SMTPContractError("Future mailbox queue partly present")
        if state=="provisioned_inactive":
            queue_state=QUEUE.inspect(spec)["state"]
            if queue_state!="disabled_empty":
                raise SMTPContractError("Future queue is not explicitly disabled")
        else:
            queue_state="absent"
    except (HUB.MailHubRegistryError,CREDENTIAL.CredentialAuthError,
            RUNTIME.RuntimeIsolationError,QUEUE.QueueAuditError,
            sqlite3.Error,OSError) as exc:
        raise SMTPContractError("Current owner/credential binding unavailable") from exc
    return IdentityContract(
        account_id,actor,spec.sender,port,spec.slot,spec.queue_path,
        spec.keychain_service,spec.keychain_account,queue_state,
        bool(formal["enabled"]))


def inspect_one_readonly(db:Path,runtime_root:Path,
                         actor:str,account_id:str,*,physical_map=None)->dict:
    contract=_contract(db,runtime_root,actor,account_id,
                       physical_map=physical_map)
    return {
        "ok":True,"account_id":contract.account_id,
        "original_physical_port":contract.physical_port,
        "isolated_queue_state":contract.isolated_queue_state,
        "formal_mailbox_enabled":contract.formal_mailbox_enabled,
        "real_sender_release_blockers":(
            ["formal_mailbox_disabled"] if not contract.formal_mailbox_enabled
            else ["no_real_smtp_worker_commissioned"]),
        # The derived reference is not the current mailbox secret and is
        # never read or logged. Public outputs omit service/account values.
        "keychain_reference_derived":True,
        "credential_reference_fingerprint":hashlib.sha256(
            (contract.keychain_service+"\n"+contract.keychain_account).
            encode()).hexdigest()[:16],
        "credential_available":"not_checked",
        "credential_loaded":False,
        "smtp_authenticated":False,
        "smtp_messages_sent":0,
        "approval_proved":False,"queue_reserved":False,
        "live_multi_account_smtp_commissioned":False,
        "can_send":False,
    }


def inspect_pair_readonly(db:Path,runtime_root:Path,
                          accounts:tuple[tuple[str,str],...],
                          *,physical_map=None)->dict:
    """Unique per-account queue AND Keychain references, never a grant."""
    if len(accounts)<2 or len(accounts)>8 or len(set(accounts))!=len(accounts):
        raise SMTPContractError("Two distinct owner-account bindings required")
    contracts=[
        _contract(db,runtime_root,actor,account,physical_map=physical_map)
        for actor,account in accounts
    ]
    unique_checks={
        "account":{item.account_id for item in contracts},
        "owner":{item.actor for item in contracts},
        "mailbox":{item.sender for item in contracts},
        "runtime_slot":{item.slot for item in contracts},
        "private_queue":{item.queue_path.resolve() for item in contracts},
        "keychain_reference":{
            (item.keychain_service,item.keychain_account) for item in contracts},
    }
    if any(len(entries)!=len(contracts) for entries in unique_checks.values()):
        raise SMTPContractError("Accounts share an outbound identity or secret reference")
    reports={
        item.account_id:inspect_one_readonly(
            db,runtime_root,item.actor,item.account_id,physical_map=physical_map)
        for item in contracts
    }
    return {
        "ok":True,"strict_account_isolation":True,
        "mailboxes_checked":len(contracts),
        "unique_credential_references":True,
        "per_mailbox_private_queue_unique":True,
        "legacy_queue_reused":False,
        "credential_values_read":False,
        "smtp_connections_opened":0,
        "smtp_messages_sent":0,
        "queue_writes":0,
        "physical_4192_retired":False,
        "can_send":False,
        "accounts":reports,
    }


def simulate_fake_smtp_auth_only(specs:tuple,*,test_mode:bool=False):
    """Synthetic per-account SMTP login + NOOP; no mail send method exists."""
    if (not test_mode or len(specs)!=2
            or not all(isinstance(s,RUNTIME.RuntimeSpec)
                       and s.sender.endswith("@example.test") for s in specs)):
        raise SMTPContractError("Real SMTP credential rehearsal forbidden")
    if len({s.slot for s in specs})!=2:
        raise SMTPContractError("Mock accounts are not separate")
    records={s.slot:FAKE.synthetic_record(s) for s in specs}
    provider=FAKE.FakeCredentialProvider(records)
    factory=FAKE.FakeConnectionFactory(records)
    for spec in specs:
        credential=provider.get(spec)
        smtp=factory.smtp(spec,credential)
        try:
            smtp.login(spec.sender,credential.secret)
            if smtp.noop()[0]!=250:
                raise SMTPContractError("Synthetic SMTP probe failed")
        finally:
            smtp.quit()
    return {
        "ok":True,"mode":"fictional_smtp_auth_only",
        "authenticated_accounts":2,
        "distinct_credential_references":True,
        "smtp_auth_mocked":True,"smtp_data_attempted":False,
        "smtp_messages_sent":0,"real_keychain_read":False,
        "can_send":False,
    }
