"""4193 account-bound routing seam for existing isolated M660 workers.

Synthetic-only. Never exposes SMTP/IMAP/send operations or spawns a worker
outside the supervisor's temporary-fixture and fictional-identity guards.
"""
from __future__ import annotations
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
from multi_sales_mailbox_engine_registry import MailboxContext,EngineRegistry,MailboxEngineError
from multi_sales_mail_hub_supervisor_m660 import SyntheticMailboxSupervisor


class SyntheticWorkerGateway:
    def __init__(self, database:Path, runtime_root:Path):
        self.supervisor=SyntheticMailboxSupervisor(database,runtime_root)
        self.database=Path(database)
        self.runtime_root=Path(runtime_root)
        self.registry=EngineRegistry(lambda context:context)

    def _context(self, actor:str, account_id:str)->MailboxContext:
        account=HUB.inspect_readonly(self.database,actor,account_id)
        if account.get('mailbox_id','').endswith('@example.test') is not True:
            raise MailboxEngineError('Production mailboxes forbidden in synthetic gateway')
        spec=RUNTIME.spec_for(account,self.runtime_root)
        return MailboxContext(spec.account_id,spec.owner_user_id,spec.sender,
                              spec.queue_path,spec.keychain_service+':'+spec.keychain_account)

    def start(self, actor:str, account_id:str):
        ctx=self._context(actor,account_id)
        self.registry.get(ctx)
        return self.supervisor.start(actor,account_id)

    def request(self, actor:str, account_id:str, payload:dict):
        ctx=self._context(actor,account_id)
        self.registry.for_owner(ctx.account_id,actor)
        return self.supervisor.request(actor,account_id,payload)

    def close(self):
        self.supervisor.close_all()
