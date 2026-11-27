"""M6-66 signing-key commissioning design, NOT a live 4193 credential route.

An isolated worker can eventually use these independently named macOS
Keychain HMAC credentials. All evidence reads are owner-scoped and read-only.
There is no production provisioning, sender grant, server route or launchd
integration. Tests inject a fake Keychain runner; no real secrets are read.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import multi_sales_mail_hub_credential_m662 as IDENTITY
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME

KEY_SERVICE="com.lanjing.crm.mailhub.4193.sign."
EPOCH=re.compile(r"e[1-9][0-9]{0,7}\Z")
PURPOSES=frozenset(("request","receipt","mime_proof"))
DOMAIN=b"lanjing.mailhub.4193.signing-key.m666.v1\n"


class SigningKeyError(ValueError):
    pass


@dataclass(frozen=True)
class SigningKeyRef:
    account_id:str
    owner_user_id:str
    sender:str
    slot:str
    epoch:str
    service:str
    account:str


def reference(spec:RUNTIME.RuntimeSpec,epoch:str)->SigningKeyRef:
    try:
        IDENTITY.validate_spec(spec)
    except IDENTITY.CredentialAuthError:
        raise SigningKeyError("Untrusted mailbox identity") from None
    if not isinstance(epoch,str) or not EPOCH.fullmatch(epoch):
        raise SigningKeyError("Invalid key epoch")
    return SigningKeyRef(spec.account_id,spec.owner_user_id,
                         spec.sender,spec.slot,epoch,
                         KEY_SERVICE+spec.slot[:32]+"."+epoch,spec.sender)


POLICY_SCHEMA="""CREATE TABLE IF NOT EXISTS m666_signing_key_epochs (
 account_id TEXT NOT NULL,owner_user_id TEXT NOT NULL,
 slot TEXT NOT NULL,epoch TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('active','verify_only','revoked')),
 PRIMARY KEY(slot,epoch)
)"""


def install_synthetic_policy(spec:RUNTIME.RuntimeSpec,rows:tuple,*,test_mode=False):
    """Writes only an example.test temporary control.sqlite3 test fixture."""
    reference(spec,"e1")
    path=spec.control_path
    temp=Path(tempfile.gettempdir()).resolve()
    if (not test_mode or os.environ.get("CRM_TEST_MODE")!="1"
        or not spec.sender.endswith("@example.test")
        or temp not in path.resolve().parents
        or RUNTIME._read_control(spec)!="provisioned_inactive"):
        raise SigningKeyError("Cannot configure a real signing key policy")
    if (not isinstance(rows,tuple) or
        len(rows)<1 or len(rows)>8 or
        sum(status=="active" for _,status in rows)!=1
        or any(not isinstance(name,str) or not EPOCH.fullmatch(name)
               or status not in ("active","verify_only","revoked")
               for name,status in rows)
        or len({name for name,_ in rows})!=len(rows)):
        raise SigningKeyError("Invalid signing key policy fixture")
    with sqlite3.connect(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(POLICY_SCHEMA)
        conn.execute("DELETE FROM m666_signing_key_epochs WHERE slot=?",
                     (spec.slot,))
        conn.executemany("""INSERT INTO m666_signing_key_epochs
          VALUES(?,?,?,?,?)""",
          [(spec.account_id,spec.owner_user_id,spec.slot,name,status)
           for name,status in rows])
        conn.commit()


def policy_readonly(spec:RUNTIME.RuntimeSpec)->dict:
    reference(spec,"e1")
    if RUNTIME._read_control(spec)!="provisioned_inactive":
        raise SigningKeyError("Mailbox runtime not commissioned")
    try:
        with sqlite3.connect(spec.control_path.resolve().as_uri()+"?mode=ro",
                             uri=True,timeout=4) as conn:
            conn.execute("PRAGMA query_only=ON")
            rows=conn.execute("""SELECT account_id,owner_user_id,slot,epoch,state
                  FROM m666_signing_key_epochs ORDER BY epoch""").fetchall()
    except (OSError,sqlite3.Error):
        raise SigningKeyError("Signing key policy not commissioned") from None
    if (not rows or len(rows)>8
        or any((a,u,s)!=(spec.account_id,spec.owner_user_id,spec.slot)
               or not EPOCH.fullmatch(e)
               or st not in ("active","verify_only","revoked")
               for a,u,s,e,st in rows)
        or len({e for _,_,_,e,_ in rows})!=len(rows)
        or sum(st=="active" for *_,st in rows)!=1):
        raise SigningKeyError("Conflicting signing key policy")
    return {e:st for _,_,_,e,st in rows}


class KeychainSigningReader:
    """Reads a 32-byte key represented by 64 hex characters in Keychain.

    Passwords are never accepted through CLI args, env, HTTP, logs, or DB.
    No legacy pilot session/SMTP password is accepted as a fallback.
    """
    def __init__(self,*,runner=None,platform=None):
        self.runner=runner if runner is not None else subprocess.run
        self.platform=platform if platform is not None else sys.platform

    def read(self,ref:SigningKeyRef)->bytes:
        if (not isinstance(ref,SigningKeyRef)
            or not EPOCH.fullmatch(ref.epoch)
            or not HUB.IDS.fullmatch(ref.account_id)
            or not HUB.USERS.fullmatch(ref.owner_user_id)
            or not isinstance(ref.sender,str)
            or ref.sender!=ref.sender.lower()
            or ref.sender.count("@")!=1
            or ref.slot!=HUB._slot(ref.account_id,ref.sender)
            or ref.service!=KEY_SERVICE+ref.slot[:32]+"."+ref.epoch
            or ref.account!=ref.sender
            or not re.fullmatch("[a-f0-9]{64}",ref.slot)):
            raise SigningKeyError("Signing key descriptor invalid")
        if self.platform!="darwin":
            raise SigningKeyError("macOS Keychain required")
        try:
            proc=self.runner(["/usr/bin/security","find-generic-password",
                 "-s",ref.service,"-a",ref.account,"-w"],
                 check=False,capture_output=True,timeout=10)
        except (OSError,subprocess.SubprocessError):
            raise SigningKeyError("Signing key unavailable") from None
        raw=proc.stdout if proc.returncode==0 else b""
        if isinstance(raw,bytes):
            raw=raw.removesuffix(b"\r\n").removesuffix(b"\n")
        if not isinstance(raw,bytes) or not re.fullmatch(rb"[0-9a-fA-F]{64}",raw):
            raise SigningKeyError("Signing key unavailable")
        return bytes.fromhex(raw.decode("ascii"))


def _canonical(value:dict)->bytes:
    try:
        raw=json.dumps(value,ensure_ascii=True,sort_keys=True,
                       separators=(",",":"),allow_nan=False).encode("ascii")
    except (TypeError,ValueError,UnicodeError):
        raise SigningKeyError("Noncanonical signing assertion") from None
    if len(raw)>4096:
        raise SigningKeyError("Signing assertion too large")
    return raw


def _signature(secret:bytes,purpose:str,body:dict)->str:
    if purpose not in PURPOSES or not isinstance(secret,bytes) or len(secret)!=32:
        raise SigningKeyError("Signing key or purpose invalid")
    subkey=hmac.new(secret,DOMAIN+purpose.encode("ascii"),
                    hashlib.sha256).digest()
    return hmac.new(subkey,_canonical(body),hashlib.sha256).hexdigest()


FIELDS={"version","slot","account_id","owner_user_id","sender",
        "epoch","purpose","payload"}


def sign_readonly(spec,*,reader:KeychainSigningReader,
                  purpose:str,payload:dict)->dict:
    """Dormant signing primitive; result is NOT a mail send authorization."""
    epochs=policy_readonly(spec)
    active=[e for e,s in epochs.items() if s=="active"][0]
    ref=reference(spec,active)
    signed={"version":3,"slot":spec.slot,"account_id":spec.account_id,
            "owner_user_id":spec.owner_user_id,"sender":spec.sender,
            "epoch":active,"purpose":purpose,"payload":payload}
    secret=reader.read(ref)
    try:mac=_signature(secret,purpose,signed)
    finally:del secret
    if policy_readonly(spec)!=epochs:
        raise SigningKeyError("Key policy changed during signing")
    return {**signed,"mac":mac,"can_send":False}


def verify_readonly(spec,assertion:dict,*,reader:KeychainSigningReader,
                    purpose:str,new_operation:bool)->dict:
    if (not isinstance(assertion,dict)
        or set(assertion)!=FIELDS|{"mac","can_send"}
        or type(assertion["version"]) is not int or assertion["version"]!=3
        or assertion["slot"]!=spec.slot or
        assertion["account_id"]!=spec.account_id
        or assertion["owner_user_id"]!=spec.owner_user_id
        or assertion["sender"]!=spec.sender
        or assertion["purpose"]!=purpose
        or assertion["can_send"] is not False
        or not isinstance(assertion["payload"],dict)
        or not isinstance(assertion["mac"],str)):
        raise SigningKeyError("Wrong signed employee mailbox assertion")
    epoch=assertion["epoch"]
    epochs=policy_readonly(spec)
    allowed=epochs.get(epoch)
    if (allowed is None or allowed=="revoked" or
        (new_operation and allowed!="active") or
        (not new_operation and purpose!="receipt" and allowed!="active")):
        raise SigningKeyError("Key epoch no longer authorizes operation")
    unsigned={k:assertion[k] for k in FIELDS}
    secret=reader.read(reference(spec,epoch))
    try:expected=_signature(secret,purpose,unsigned)
    finally:del secret
    if not hmac.compare_digest(assertion["mac"],expected):
        raise SigningKeyError("Signature mismatch")
    if policy_readonly(spec)!=epochs:
        raise SigningKeyError("Key policy changed during verification")
    return assertion["payload"]
