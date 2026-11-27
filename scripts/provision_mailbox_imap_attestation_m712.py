#!/usr/bin/env python3
"""Shared 4192/4193 IMAP signing key provisioner; no customer data writes.

--check only inspects the formal mailbox binding. --install (explicit) adds
an Ed25519 private seed directly to macOS Keychain and pins its public key.
Neither operation activates signature enforcement or restarts a service.
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

BASE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BASE/"server"))
import multi_sales_imap_attestation_m710 as SIGN
import multi_sales_imap_keychain_m710 as KEYCHAIN

DB=BASE/"server/data/lanjing_crm.db"
PUBLIC=BASE/"runtime/imap_attestation_public_keys.json"
MAILBOXES={
    "alex":("alex@lanjingchemical.com",4192),
    "iris":("iris@lanjingchemical.com",4193),
}


def current_account(mail,port):
    with sqlite3.connect(DB.resolve().as_uri()+"?mode=ro",uri=True,timeout=5) as conn:
        conn.execute("PRAGMA query_only=ON")
        rows=conn.execute("""SELECT c.id FROM channel_accounts c
          JOIN user_channel_bindings b ON b.account_id=c.id
          JOIN crm_users u ON u.id=b.user_id
          JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
          WHERE c.company_id='LANJING' AND c.channel='email'
            AND c.address_normalized=?
            AND c.verification_status='verified'
            AND b.active=1 AND b.permission='owner'
            AND u.status='active' AND u.role IN ('admin','sales')
            AND p.status='ready' AND p.transport_key=?""",
            (mail,f"http://127.0.0.1:{port}")).fetchall()
    if len(rows)!=1:
        raise RuntimeError("mailbox must have one verified physical owner")
    return rows[0][0]


def _store_seed(service,mail,seed):
    """Never put signing material in argv, files, environment or stdout."""
    security=ctypes.CDLL(
        "/System/Library/Frameworks/Security.framework/Security")
    add=security.SecKeychainAddGenericPassword
    add.argtypes=[ctypes.c_void_p,ctypes.c_uint32,ctypes.c_char_p,
                  ctypes.c_uint32,ctypes.c_char_p,ctypes.c_uint32,
                  ctypes.c_char_p,ctypes.c_void_p]
    add.restype=ctypes.c_int32
    service_b=service.encode("ascii")
    mail_b=mail.encode("ascii")
    raw=base64.b64encode(seed)
    status=add(None,len(service_b),service_b,len(mail_b),mail_b,
               len(raw),raw,None)
    if status!=0:
        raise RuntimeError(f"Keychain installation refused (OSStatus {status})")


def install(mail,port):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    account=current_account(mail,port)  # no key is generated for an invalid bind
    service=f"com.lanjing.crm.imap-attestation.{port}"
    seed=KEYCHAIN.read_seed(service,mail)
    created=False
    if seed is None:
        seed=Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.Raw,serialization.PrivateFormat.Raw,
            serialization.NoEncryption())
        _store_seed(service,mail,seed)
        created=True
        if KEYCHAIN.read_seed(service,mail)!=seed:
            raise RuntimeError("Keychain readback failed; public pin not installed")
    pub=SIGN.public_key_b64(seed)
    record={"version":SIGN.VERSION,"accounts":{},"required_accounts":[]}
    if PUBLIC.exists():
        record=json.loads(PUBLIC.read_text(encoding="utf-8"))
        if (record.get("version")!=SIGN.VERSION
                or not isinstance(record.get("accounts"),dict)
                or not isinstance(record.get("required_accounts"),list)):
            raise RuntimeError("Existing public trust store is not compatible")
    previous=record["accounts"].get(account)
    if previous and previous!=pub:
        raise RuntimeError("Pinned key changed; manual key rotation required")
    record["accounts"][account]=pub
    PUBLIC.parent.mkdir(parents=True,exist_ok=True)
    fd,temp=tempfile.mkstemp(prefix=".imap-pin-",dir=str(PUBLIC.parent))
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as file:
            json.dump(record,file,sort_keys=True,indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temp,0o600)
        os.replace(temp,PUBLIC)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    return {"ok":True,"account_id":account,"key_id":SIGN.key_id(pub),
            "keychain_created":created,"public_pin_installed":True,
            "enforcement_enabled":account in record["required_accounts"],
            "service_restarted":False}


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--mailbox",choices=MAILBOXES,required=True)
    choice=parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--check",action="store_true")
    choice.add_argument("--install",action="store_true")
    args=parser.parse_args()
    mail,port=MAILBOXES[args.mailbox]
    if args.check:
        try:
            account=current_account(mail,port)
            print(json.dumps({"ok":True,"ready_for_provisioning":True,
                              "account_id":account,"port":port}))
        except (OSError,sqlite3.Error,RuntimeError):
            print(json.dumps({"ok":True,"ready_for_provisioning":False,
                              "reason":"formal_verified_binding_missing",
                              "port":port}))
    else:
        print(json.dumps(install(mail,port)))


if __name__=="__main__":
    main()
