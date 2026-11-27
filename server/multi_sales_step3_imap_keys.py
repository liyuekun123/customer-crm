"""Per-mailbox Ed25519 scan signer derived from the external CRM Vault key.

No macOS Keychain. Distinct domain-separated account keys; no private seed
or raw master key is ever returned in HTTP. Production public trust pins are
reviewed/installed separately during mailbox cutover, never silently changed.
"""
from __future__ import annotations
import hashlib
import hmac
import re
import multi_sales_mail_hub_m658 as HUB
import multi_sales_smtp_vault_m737 as VAULT
import multi_sales_imap_attestation_m710 as ATTEST

DOMAIN=b'lanjing.4193.step3.imap.attestation.ed25519.v1\x00'
class Step3SigningDenied(ValueError):pass

def derive_seed(account_id:str,owner_user_id:str,sender:str,*,master=None)->bytes:
    if (not HUB.IDS.fullmatch(account_id or '') or
        not HUB.USERS.fullmatch(owner_user_id or '') or
        not isinstance(sender,str) or
        not ATTEST.MAILBOX_PATTERN.fullmatch(sender)):
        raise Step3SigningDenied('Invalid mailbox signing identity')
    try:
        key=VAULT.master_key(create=False) if master is None else master
        if not isinstance(key,bytes) or len(key)!=32:
            raise Step3SigningDenied('CRM signing root unavailable')
        return hmac.new(key,DOMAIN+
                        ('\n'.join((account_id,owner_user_id,sender))).encode(),
                        hashlib.sha256).digest()
    except (VAULT.VaultUnavailable,ValueError,TypeError):
        raise Step3SigningDenied('CRM signing root unavailable') from None

def public_key(account_id,owner_user_id,sender,*,master=None):
    seed=derive_seed(account_id,owner_user_id,sender,master=master)
    return ATTEST.public_key_b64(seed)
