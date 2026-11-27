"""M6-65 per-account signing key epochs, SYNTHETIC TEST ONLY.

Version 2 security envelope for a future 4193 mail hub. This module does
not read the macOS Keychain and MUST NOT be treated as production auth:
the fixture key material is deterministic and explicitly nonsecret.
The real adapter will have to supply nonexportable per-account secrets.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass

import multi_sales_mail_hub_runtime_m659 as RUNTIME


class KeyIsolationError(ValueError):
    pass


PURPOSES=frozenset({"request","receipt","mime_proof"})
EPOCH=re.compile(r"e[1-9][0-9]{0,7}\Z")
DOMAIN=b"lanjing.mailhub.4193.m665.synthetic.v2\n"
MAX_SIZE=3000


def canonical(value):
    try:
        data=json.dumps(value,sort_keys=True,ensure_ascii=True,
                        separators=(",",":"),allow_nan=False).encode("ascii")
    except (TypeError,ValueError,UnicodeError):
        raise KeyIsolationError("Noncanonical key assertion") from None
    if len(data)>MAX_SIZE:
        raise KeyIsolationError("Key assertion oversized")
    return data


@dataclass(frozen=True)
class KeyEpoch:
    slot:str
    name:str
    secret:bytes
    can_sign:bool


class SyntheticAccountKeyring:
    """Worker-owned, account-scoped synthetic rotating keyring.

    Old receipts may remain verifiable after rotation, but no retired key
    can sign or authorize a newly submitted operation.
    """
    def __init__(self,spec:RUNTIME.RuntimeSpec,epochs:list[KeyEpoch],active:str):
        if (not isinstance(spec,RUNTIME.RuntimeSpec) or
            not spec.sender.endswith("@example.test") or
            spec.slot!=RUNTIME.HUB._slot(spec.account_id,spec.sender) or
            not EPOCH.fullmatch(active or "")):
            raise KeyIsolationError("Fictional mailbox identity required")
        by_name={}
        for item in epochs:
            if (not isinstance(item,KeyEpoch) or item.slot!=spec.slot or
                not EPOCH.fullmatch(item.name) or item.name in by_name or
                not isinstance(item.secret,bytes) or len(item.secret)!=32):
                raise KeyIsolationError("Cross-account or invalid key epoch")
            by_name[item.name]=item
        if active not in by_name or not by_name[active].can_sign:
            raise KeyIsolationError("Active signing key not provisioned")
        self.spec=spec
        self._epochs=by_name
        self.active=active

    def _key(self,epoch:str,purpose:str):
        if purpose not in PURPOSES:
            raise KeyIsolationError("Unknown signature purpose")
        item=self._epochs.get(epoch)
        if item is None:
            raise KeyIsolationError("Unrecognized key epoch")
        return hmac.new(item.secret,DOMAIN+purpose.encode("ascii"),
                        hashlib.sha256).digest()

    def sign(self,purpose:str,payload:dict)->dict:
        if not isinstance(payload,dict):
            raise KeyIsolationError("Signature payload must be a mapping")
        unsigned={"version":2,"slot":self.spec.slot,
                  "account_id":self.spec.account_id,
                  "owner_user_id":self.spec.owner_user_id,
                  "epoch":self.active,"purpose":purpose,
                  "payload":payload}
        mac=hmac.new(self._key(self.active,purpose),canonical(unsigned),
                     hashlib.sha256).hexdigest()
        return {**unsigned,"mac":mac}

    def verify(self,assertion:dict,purpose:str,*,new_operation:bool)->dict:
        required={"version","slot","account_id","owner_user_id",
                  "epoch","purpose","payload","mac"}
        if not isinstance(assertion,dict) or set(assertion)!=required:
            raise KeyIsolationError("Malformed signature assertion")
        if (type(assertion["version"]) is not int or assertion["version"]!=2
            or assertion["slot"]!=self.spec.slot
            or assertion["account_id"]!=self.spec.account_id
            or assertion["owner_user_id"]!=self.spec.owner_user_id
            or assertion["purpose"]!=purpose
            or not isinstance(assertion["payload"],dict)
            or not isinstance(assertion["mac"],str)):
            raise KeyIsolationError("Cross-account signature mismatch")
        epoch=assertion["epoch"]
        item=self._epochs.get(epoch)
        if item is None or (new_operation and (
            epoch!=self.active or not item.can_sign)):
            raise KeyIsolationError("Key rotated or revoked")
        unsigned={k:v for k,v in assertion.items() if k!="mac"}
        expected=hmac.new(self._key(epoch,purpose),canonical(unsigned),
                          hashlib.sha256).hexdigest()
        if not hmac.compare_digest(assertion["mac"],expected):
            raise KeyIsolationError("Signature verification failed")
        return assertion["payload"]


def fixture_keyring(spec,*,active="e2",retire_old=True):
    """Deterministic FAKE keys used only by isolated tests, NEVER real."""
    if not spec.sender.endswith("@example.test"):
        raise KeyIsolationError("Cannot derive synthetic keys for real email")
    entries=[]
    for name in ("e1","e2"):
        secret=hashlib.sha256(
            f"synthetic-not-secret|m665|{spec.slot}|{name}".encode()).digest()
        entries.append(KeyEpoch(spec.slot,name,secret,
                                 name==active or not retire_old))
    return SyntheticAccountKeyring(spec,entries,active)
