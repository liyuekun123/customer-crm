"""Child-only, fail-closed Keychain credential loader for future 4193 workers.

Not wired to production. Requires explicit in-child authorization, never
called by the 4193 HTTP router or M660 synthetic supervisor.
"""
from __future__ import annotations
import os
import subprocess
from dataclasses import dataclass
from multi_sales_mail_hub_runtime_m659 import RuntimeSpec

class ChildCredentialDenied(ValueError):pass

@dataclass(frozen=True)
class ChildCredentialScope:
    account_id:str
    owner_user_id:str
    sender:str
    slot:str


def read_child_credential(spec:RuntimeSpec, scope:ChildCredentialScope,
                          *,enabled:bool=False, runner=None)->str:
    if not enabled or os.environ.get('LANJING_4193_CHILD_KEYCHAIN_READ_ENABLED')!='1':
        raise ChildCredentialDenied('Child Keychain access not commissioned')
    if (not isinstance(spec,RuntimeSpec) or
        (spec.account_id,spec.owner_user_id,spec.sender,spec.slot)!=
        (scope.account_id,scope.owner_user_id,scope.sender,scope.slot) or
        spec.keychain_account!=spec.sender or
        spec.keychain_service!='com.lanjing.crm.mailhub.4193.'+spec.slot[:32]):
        raise ChildCredentialDenied('Keychain scope mismatch')
    if os.environ.get('CRM_TEST_MODE')=='1' and runner is None:
        raise ChildCredentialDenied('Real Keychain prohibited in tests')
    invoke=runner or subprocess.run
    try:
        result=invoke(['/usr/bin/security','find-generic-password',
                       '-s',spec.keychain_service,'-a',spec.keychain_account,'-w'],
                      capture_output=True,text=True,check=False,timeout=10)
    except (OSError,subprocess.SubprocessError):
        raise ChildCredentialDenied('Keychain lookup unavailable') from None
    if result.returncode!=0 or not result.stdout.rstrip('\r\n'):
        raise ChildCredentialDenied('Keychain credential unavailable')
    return result.stdout.rstrip('\r\n')
