"""Owner-authorized 4193 mailbox context supervisor; no outbound activation.

The same path handles Alex, Iris and new employees. It never stores plaintext
credentials in its registry or uses macOS Keychain. A fresh owner/Vault check
is performed for each worker bootstrap; revoked identities cannot be reused.
"""
from __future__ import annotations
from pathlib import Path
from threading import RLock

import multi_sales_smtp_settings_m736 as SETTINGS
import multi_sales_mailbox_server_vault as VAULT
from multi_sales_mailbox_engine_registry import MailboxContext, MailboxEngineError
from multi_sales_legacy_engine_worker import probe_original_engine

class SupervisorDenied(ValueError):pass

class VaultMailboxSupervisor:
    def __init__(self,database:Path,runtime_root:Path,legacy_root:Path,
                 *,resolver=None,loader=None,worker=None):
        self.database=Path(database)
        self.runtime_root=Path(runtime_root)
        self.legacy_root=Path(legacy_root)
        self._resolve=resolver or SETTINGS.resolve_owner_spec
        self._load=loader or VAULT.load_for_worker
        self._worker=worker or probe_original_engine
        self._lock=RLock()
        self._last:dict[str,tuple[str,str,str]]={}

    def bootstrap(self,actor:str,account_id:str,*,enabled:bool=False):
        if not enabled:raise SupervisorDenied('Mailbox worker not commissioned')
        with self._lock:
            try:
                spec=self._resolve(self.database,self.runtime_root,actor,account_id)
                if (spec.account_id!=account_id or spec.owner_user_id!=actor or
                    not spec.queue_path.is_absolute()):
                    raise SupervisorDenied('Owner or queue mismatch')
                context=MailboxContext(spec.account_id,spec.owner_user_id,
                    spec.sender,spec.queue_path,'crm-vault:'+spec.slot)
                # No password caching: revocation and rotation are evaluated
                # on every call, including after an earlier successful boot.
                secret=self._load(self.database,self.runtime_root,actor,
                    account_id,spec,enabled=True)
                result=self._worker(context,secret,root=self.legacy_root)
                if (result.get('account_id')!=account_id or
                    result.get('owner_user_id')!=actor or
                    result.get('sender')!=spec.sender or
                    result.get('queue')!=str(spec.queue_path.resolve())):
                    raise SupervisorDenied('Worker identity mismatch')
                self._last[account_id]=(actor,spec.sender,str(spec.queue_path.resolve()))
                return {'ok':True,'account_id':account_id,'owner_user_id':actor,
                        'sender':spec.sender,'queue':str(spec.queue_path.resolve()),
                        'credential_storage':'crm_encrypted_vault',
                        'worker_verified':True}
            except (SETTINGS.SMTPSettingsRefused,VAULT.ServerCredentialDenied,
                    MailboxEngineError,OSError,ValueError,KeyError) as exc:
                self._last.pop(account_id,None)
                raise SupervisorDenied('Owner-bound mailbox bootstrap refused') from None

    def last_identity(self,actor:str,account_id:str):
        with self._lock:
            value=self._last.get(account_id)
            if value is None or value[0]!=actor:
                raise SupervisorDenied('Cross-account worker access refused')
            return value
