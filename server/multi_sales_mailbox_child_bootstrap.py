"""Isolated mailbox child bootstrap: no real Keychain access in this stage.

The parent may pass only immutable identity; never password, MAIL_USER,
MAIL_PASS or SMTP release flags. Synthetic child is the only runnable mode.
"""
from __future__ import annotations
import os
import re
from dataclasses import dataclass
from pathlib import Path

from multi_sales_mail_hub_runtime_m659 import RuntimeSpec


class ChildBootstrapDenied(ValueError):
    pass


@dataclass(frozen=True)
class ChildIdentity:
    account_id:str
    owner_user_id:str
    sender:str
    slot:str
    keychain_service:str
    keychain_account:str


def descriptor(spec:RuntimeSpec)->ChildIdentity:
    if (not isinstance(spec,RuntimeSpec) or
        spec.keychain_account!=spec.sender or
        not spec.keychain_service.startswith('com.lanjing.crm.mailhub.4193.') or
        not re.fullmatch(r'[a-z0-9_.+\-]+@[a-z0-9.\-]+',spec.sender)):
        raise ChildBootstrapDenied('Unverified immutable mailbox descriptor')
    return ChildIdentity(spec.account_id,spec.owner_user_id,spec.sender,
                         spec.slot,spec.keychain_service,spec.keychain_account)


def sanitized_parent_environment()->dict[str,str]:
    """Allowlist only safe launch variables, independent of parent mail state."""
    return {'PATH':'/usr/bin:/bin','PYTHONUNBUFFERED':'1'}


def synthetic_child_command(spec:RuntimeSpec,database:Path,runtime_root:Path,
                            executable:str,worker_script:Path)->list[str]:
    ident=descriptor(spec)
    if not ident.sender.endswith('@example.test') or os.environ.get('CRM_TEST_MODE')!='1':
        raise ChildBootstrapDenied('Synthetic child requires fictional identity and test mode')
    import tempfile
    tmp=Path(tempfile.gettempdir()).resolve()
    for item in (database,runtime_root):
        if tmp not in Path(item).resolve().parents:
            raise ChildBootstrapDenied('Synthetic child must use temp fixtures')
    return [executable,str(worker_script),'--synthetic','--crm-db',str(database),
            '--account-id',ident.account_id,'--owner-user-id',ident.owner_user_id,
            '--runtime-root',str(runtime_root)]


def real_child_credential(*args,**kwargs):
    """Fail closed: production child Keychain commissioning not authorized."""
    raise ChildBootstrapDenied('Production Keychain worker not commissioned')
