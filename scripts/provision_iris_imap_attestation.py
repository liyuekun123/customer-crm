#!/usr/bin/env python3
"""One-time local operator command to provision Iris's IMAP Ed25519 signing.

Private seed is generated in memory and written directly to macOS Keychain,
never to argv, source tree, stdout, a .env file, logs or SQLite. Only the
public verification key is pinned in CRM/runtime. Does not restart services,
enable environment flags, send mail or alter any business database.

Run from the project venv on the Mac with explicit --install.
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))

import multi_sales_imap_attestation_m710 as SIG
import multi_sales_imap_keychain_m710 as KEYCHAIN

KEYCHAIN_SERVICE="com.lanjing.crm.imap-attestation.4193"
MAIL="iris@lanjingchemical.com"
DB=ROOT/"server/data/lanjing_crm.db"
PUBLIC=ROOT/"runtime/imap_attestation_public_keys.json"


def _current_account():
    with sqlite3.connect(DB.resolve().as_uri()+"?mode=ro",
                         uri=True,timeout=5) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        rows=conn.execute("""SELECT c.id FROM channel_accounts c
            JOIN user_channel_bindings b ON b.account_id=c.id
            JOIN crm_users u ON u.id=b.user_id
            JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
            WHERE c.company_id='LANJING' AND c.channel='email'
              AND c.address_normalized=? AND c.enabled=1
              AND c.verification_status='verified'
              AND b.active=1 AND b.permission='owner'
              AND u.status='active' AND u.role IN ('admin','sales')
              AND p.status='ready'
              AND p.transport_key='http://127.0.0.1:4193'""",
            (MAIL,)).fetchall()
    if len(rows)!=1:
        raise RuntimeError("Iris physical mailbox must have one verified owner")
    return rows[0]["id"]


def _keychain_read():
    return KEYCHAIN.read_seed(KEYCHAIN_SERVICE,MAIL)


def _keychain_store(seed):
    """Use native Security.framework, not 'security -w secret' process args."""
    security=ctypes.CDLL(
        "/System/Library/Frameworks/Security.framework/Security")
    add=security.SecKeychainAddGenericPassword
    add.argtypes=[
        ctypes.c_void_p,ctypes.c_uint32,ctypes.c_char_p,
        ctypes.c_uint32,ctypes.c_char_p,ctypes.c_uint32,
        ctypes.c_char_p,ctypes.c_void_p]
    add.restype=ctypes.c_int32
    svc=KEYCHAIN_SERVICE.encode("ascii")
    account=MAIL.encode("ascii")
    secret=base64.b64encode(seed)
    # Password is passed through the Python process's memory only.
    status=add(None,len(svc),svc,len(account),account,
               len(secret),secret,None)
    if status!=0:
        raise RuntimeError(f"Keychain signing-key install refused (OSStatus {status})")


def provision():
    account=_current_account()
    previous=_keychain_read()
    seed=previous
    created=False
    if seed is None:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )
        from cryptography.hazmat.primitives import serialization
        seed=Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.Raw,serialization.PrivateFormat.Raw,
            serialization.NoEncryption())
        _keychain_store(seed)
        created=True
        verified=_keychain_read()
        if verified!=seed:
            raise RuntimeError(
                "Keychain read-back unavailable; not installing CRM public pin")
    pub=SIG.public_key_b64(seed)
    record={"version":SIG.VERSION,"accounts":{},"required_accounts":[]}
    if PUBLIC.exists():
        record=json.loads(PUBLIC.read_text(encoding="utf-8"))
        if record.get("version")!=SIG.VERSION or not isinstance(
                record.get("accounts"),dict):
            raise RuntimeError("Existing CRM trust store requires review")
    previous_pub=record["accounts"].get(account)
    if previous_pub and previous_pub!=pub:
        raise RuntimeError("Keychain signer changed; refuse silent public-key rotation")
    record["accounts"][account]=pub
    PUBLIC.parent.mkdir(parents=True,exist_ok=True)
    fd,temp=tempfile.mkstemp(prefix=".imap-pin-",dir=str(PUBLIC.parent))
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            json.dump(record,f,ensure_ascii=False,sort_keys=True,indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(temp,0o600)
        os.replace(temp,PUBLIC)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    print(json.dumps({
        "ok":True,"account_id":account,
        "key_id":SIG.key_id(pub),"keychain_created":created,
        "public_pin_installed":True,
        "signing_service_restart_performed":False,
        "strong_enforcement_enabled":False,
    }))


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--install",action="store_true")
    args=parser.parse_args()
    if not args.install:
        parser.error("requires explicit --install; no default mutation")
    provision()
