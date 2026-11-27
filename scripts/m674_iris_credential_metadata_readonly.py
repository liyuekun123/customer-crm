"""Bounded per-account macOS Keychain metadata-only readiness inspection.

Does not retrieve passwords or signing keys, authenticate IMAP/SMTP, fetch
emails, or change a mailbox/queue/CRM. The current Iris service stays
running and outbound disabled. No legacy Iris credential fallback.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_mail_hub_auth_readiness_m674 as AUTH
import multi_sales_mail_hub_commission_m670 as COMMISSION
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_sidecar_m672 as SIDECAR


class InspectionBlocked(ValueError):
    pass


def _health(port:int):
    if port not in (4192,4193):
        raise InspectionBlocked("Only official local mail health permitted")
    with httpx.Client(timeout=5,trust_env=False,
                      follow_redirects=False) as client:
        result=client.get(f"http://127.0.0.1:{port}/health")
    if result.status_code!=200:
        raise InspectionBlocked("Mail health not available")
    return result.json()


def preflight():
    alex,iris=_health(4192),_health(4193)
    if (alex.get("mailbox_id")!="alex@lanjingchemical.com"
        or alex.get("outbound_enabled") is not True
        or iris.get("mailbox_id")!="iris@lanjingchemical.com"
        or iris.get("outbound_enabled") is not False
        or iris.get("read_only") is not True
        or iris.get("m671_enqueue_release_enabled") is not False
        or iris.get("m670_smtp_release_enabled") is not False
        or iris.get("mail_gate_version")!="m671-iris-dual-release-locked-v1"):
        raise InspectionBlocked("Legacy mail services not safely locked")
    db=ROOT/"server/data/lanjing_crm.db"
    owner,account=COMMISSION.exact_owner_account(db,COMMISSION.IRIS)
    spec=AUTH.prepared_spec(db,owner,account,ROOT/"runtime")
    status_path=SIDECAR.status_path(spec)
    if status_path.is_symlink() or not status_path.is_file():
        raise InspectionBlocked("Private employee sidecar absent")
    state=json.loads(status_path.read_text(encoding="utf-8"))
    if (state.get("account_id")!=spec.account_id
        or state.get("owner_user_id")!=spec.owner_user_id
        or state.get("slot")!=spec.slot
        or state.get("owner_verified") is not True
        or state.get("queue_state")!="disabled_empty"
        or state.get("outbound_enabled") is not False
        or state.get("can_send") is not False
        or state.get("credential_loaded") is not False
        or not 0<=int(time.time())-int(state.get("last_checked_unix",0))<=25):
        raise InspectionBlocked("Employee sidecar status unsafe or stale")
    proc=subprocess.run(["/bin/ps","-p",str(state["pid"])],
                        stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                        timeout=5,check=False)
    if proc.returncode:
        raise InspectionBlocked("Employee sidecar process not running")
    return db,owner,account,spec,{"ok":True,"account_id":account,
        "owner_user_id":owner,"mailbox_id":spec.sender,
        "slot":spec.slot,"keychain_service":spec.keychain_service,
        "keychain_account":spec.keychain_account,
        "credential_service_is_legacy_iris":False,
        "private_queue":"disabled_empty",
        "sidecar_pid":state["pid"],
        "keychain_metadata_checked":False,
        "password_read":False,"smtp_auth_tested":False,
        "imap_auth_tested":False,"messages_sent":0,"can_send":False,
        "outbound_enabled":False}


def inspect(*,check_keychain_metadata:bool):
    db,owner,account,spec,baseline=preflight()
    if not check_keychain_metadata:
        return baseline
    result=AUTH.inspect_metadata(
        db,owner,account,ROOT/"runtime",
        reader=AUTH.KeychainMetadataReader())
    return {**baseline,
            "keychain_metadata_checked":True,
            "keychain_item_exists":result["keychain_item_exists"],
            "credential_auth_verified":False,
            "password_read":False,"can_send":False}


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    modes=parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--preflight",action="store_true")
    modes.add_argument("--keychain-metadata-only",action="store_true")
    args=parser.parse_args()
    try:
        out=inspect(check_keychain_metadata=args.keychain_metadata_only)
        print(json.dumps(out,ensure_ascii=False,sort_keys=True))
    except (InspectionBlocked,AUTH.CredentialReadinessError,
            COMMISSION.CommissionAuditError,HUB.MailHubRegistryError,
            OSError,ValueError,httpx.HTTPError,subprocess.SubprocessError) as err:
        print(json.dumps({"ok":False,"reason":type(err).__name__,
                          "password_read":False,"can_send":False,
                          "messages_sent":0},sort_keys=True))
        raise SystemExit(1)
