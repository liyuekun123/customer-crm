#!/usr/bin/env python3
"""Activate Iris-only signed IMAP reads after 4193 health reports signing ready.

Only updates a public runtime trust policy. No production DB writes, email
calls, password exports or launchd restarts. Requires explicit --activate.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))

import multi_sales_imap_attestation_m710 as SIG
import multi_sales_imap_keychain_m710 as KEYCHAIN
from provision_iris_imap_attestation import (
    _current_account,KEYCHAIN_SERVICE,MAIL,PUBLIC,
)


def activate():
    account=_current_account()
    pinned=SIG.load_pin(PUBLIC,account)
    if not pinned:
        raise RuntimeError("Iris public verification key not yet pinned")
    signer=KEYCHAIN.read_seed(KEYCHAIN_SERVICE,MAIL)
    if signer is None or SIG.public_key_b64(signer)!=pinned:
        raise RuntimeError("Physical mailbox signer and CRM pinned public key differ")
    # Loopback-only, proxy-free health call. Never scan live IMAP as a test.
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open("http://127.0.0.1:4193/health",timeout=6) as resp:
        data=json.loads(resp.read())
    status=data.get("imap_attestation") or {}
    if (data.get("ok") is not True or
        data.get("company_id")!="LANJING" or
        data.get("mailbox_id")!=MAIL or
        data.get("service")!="lanjing-iris-email-mcp" or
        status.get("version")!=SIG.VERSION or
        status.get("signing_ready") is not True):
        raise RuntimeError("4193 signed IMAP service is not live and healthy")
    record=json.loads(PUBLIC.read_text(encoding="utf-8"))
    if (record.get("version")!=SIG.VERSION or
        record.get("accounts",{}).get(account)!=pinned):
        raise RuntimeError("Public trust store changed; refusing cutover")
    required=record.get("required_accounts",[])
    if not isinstance(required,list):
        raise RuntimeError("Invalid account enforcement policy")
    record["required_accounts"]=sorted(set([*required,account]))
    fd,tmp=tempfile.mkstemp(prefix=".imap-policy-",dir=str(PUBLIC.parent))
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as stream:
            json.dump(record,stream,ensure_ascii=False,sort_keys=True,indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp,0o600)
        os.replace(tmp,PUBLIC)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)
    print(json.dumps({"ok":True,"account_id":account,
                      "key_id":SIG.key_id(pinned),
                      "signed_scan_enforced_for_this_account":True,
                      "mail_services_restarted_by_script":False,
                      "real_imap_requests":0}))


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--activate",action="store_true")
    args=parser.parse_args()
    if not args.activate:
        parser.error("requires explicit --activate")
    activate()
