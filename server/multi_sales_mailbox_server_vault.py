"""Read server-side CRM encrypted mailbox credential; never Mac Keychain.

SMTP profile is an account-bound credential store, NOT evidence that the
same password is valid for IMAP. Caller must separately authorize IMAP use.
"""
from __future__ import annotations
from pathlib import Path
import multi_sales_smtp_settings_m736 as SETTINGS

class ServerCredentialDenied(ValueError):pass

def load_for_worker(database:Path,runtime_root:Path,actor:str,account_id:str,
                    expected_spec,*,enabled=False,reader=None)->str:
    """For future isolated worker only; production disabled by default."""
    if not enabled:raise ServerCredentialDenied('Server vault worker use not commissioned')
    try:
        spec=SETTINGS.resolve_owner_spec(database,runtime_root,actor,account_id)
        identity=lambda x:(x.account_id,x.owner_user_id,x.sender,x.slot)
        if identity(spec)!=identity(expected_spec) or actor!=spec.owner_user_id:
            raise ServerCredentialDenied('Owner or mailbox changed')
        data=SETTINGS._load(runtime_root,spec)
        if data is None:raise ServerCredentialDenied('No saved credential')
        secret=(reader or SETTINGS.VAULT.open_secret)(data,SETTINGS._aad(data))
        if not isinstance(secret,str) or not secret:
            raise ServerCredentialDenied('Credential unavailable')
        if identity(SETTINGS.resolve_owner_spec(database,runtime_root,actor,account_id))!=identity(spec):
            raise ServerCredentialDenied('Owner changed during credential read')
        return secret
    except (SETTINGS.SMTPSettingsRefused,AttributeError,OSError,ValueError):
        raise ServerCredentialDenied('Scoped CRM credential unavailable') from None
