"""Owner-scoped CRM vault -> pinned TLS IMAP read-only execution pipeline.

No HTTP exposure or implicit commission. Run only in isolated server worker.
"""
from __future__ import annotations
from pathlib import Path
import multi_sales_mailbox_server_vault as VAULT
import multi_sales_mailbox_imap_readonly as IMAP

class ReadonlyPipelineDenied(ValueError):pass

def execute(database:Path,runtime_root:Path,actor:str,account_id:str,spec,
            *,enabled=False,credential_reader=None,imap_factory=None)->dict:
    if not enabled:raise ReadonlyPipelineDenied('Read-only pipeline disabled')
    if imap_factory is None:
        imap_factory=IMAP.commissioned_tls_factory(enabled=True)
    try:
        password=VAULT.load_for_worker(
            database,runtime_root,actor,account_id,spec,
            enabled=True,reader=credential_reader)
        result=IMAP.AccountReadonlyIMAP(
            spec,password,enabled=True,factory=imap_factory).auth_only()
        if result.get('account_id')!=account_id or result.get('sender')!=spec.sender:
            raise ReadonlyPipelineDenied('Result identity mismatch')
        return result
    except (VAULT.ServerCredentialDenied,IMAP.ReadonlyIMAPDenied):
        raise ReadonlyPipelineDenied('Account read-only verification unavailable') from None
