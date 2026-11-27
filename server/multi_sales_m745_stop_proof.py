"""M745: isolated verification of old-writer stop evidence, never a production permit.

An ACK is NOT a stop certificate without trusted process identity, challenge,
epoch, runtime lock, and independently reconciled queue state. This module
only accepts synthetic fixtures. No production connection or SMTP operations.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

class StopProofRejected(ValueError):
    pass

FIELDS={"version","writer_id","mailbox","epoch","challenge","issued_at_utc",
        "pid","process_boot_id","phase","active_smtp","pending",
        "delivery_unknown","lock_generation","synthetic_only"}
WRITERS={"old-alex":"alex@example.test","old-iris":"iris@example.test"}

def _canonical(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=True).encode()

def _synthetic(root:Path):
    if os.environ.get("CRM_TEST_MODE")!="1":
        raise StopProofRejected("Production verification is not commissioned")
    root=Path(root)
    if root.is_symlink() or Path(tempfile.gettempdir()).resolve() not in root.resolve().parents:
        raise StopProofRejected("Only isolated temporary fixture roots are allowed")
    if not root.is_dir():
        raise StopProofRejected("Fixture root missing")

def _utc(value):
    if not isinstance(value,str):
        raise StopProofRejected("Invalid timestamp")
    try:
        dt=datetime.fromisoformat(value)
    except ValueError as exc:
        raise StopProofRejected("Invalid timestamp") from exc
    if dt.tzinfo is None or dt.utcoffset()!=timedelta(0):
        raise StopProofRejected("UTC timestamp required")
    return dt

def verify_stop_proofs(*,root:Path,proofs:list,keys:dict,
                       challenge:str,epoch:int,now:datetime,
                       expected_boot_ids:dict,observed_pending:dict,
                       lock_generation:int,seen_challenges:set|None=None):
    """Check two fictional process attestations and external queue observations.

    Does NOT prove actual process existence, actual flock ownership, physical
    SMTP drain, or transactional new-worker activation. Never returns can_send.
    """
    _synthetic(root)
    if (type(epoch) is not int or epoch<1 or type(lock_generation) is not int
        or lock_generation!=epoch or not isinstance(challenge,str)
        or len(challenge)<24 or len(challenge)>128):
        raise StopProofRejected("Invalid transition generation/challenge")
    if not isinstance(now,datetime) or now.tzinfo is None:
        raise StopProofRejected("Clock must be aware")
    now=now.astimezone(timezone.utc)
    if (not isinstance(proofs,list) or len(proofs)!=2
        or set(keys)!=set(WRITERS)
        or set(expected_boot_ids)!=set(WRITERS)
        or set(observed_pending)!=set(WRITERS)):
        raise StopProofRejected("Both writers and independent observations required")
    if seen_challenges is not None and challenge in seen_challenges:
        raise StopProofRejected("Replay challenge")
    observed=set()
    for item in proofs:
        if not isinstance(item,dict) or set(item)!={"body","signature"}:
            raise StopProofRejected("Malformed signed envelope")
        body=item["body"]
        if not isinstance(body,dict) or set(body)!=FIELDS:
            raise StopProofRejected("Unexpected stop proof schema")
        name=body["writer_id"]
        if name not in WRITERS or name in observed:
            raise StopProofRejected("Duplicate or unknown writer")
        observed.add(name)
        key=keys[name]
        if not isinstance(key,bytes) or len(key)!=32:
            raise StopProofRejected("Invalid test signing key")
        sig=item["signature"]
        if (not isinstance(sig,str) or len(sig)!=64
            or not hmac.compare_digest(
                hmac.new(key,_canonical(body),hashlib.sha256).hexdigest(),sig)):
            raise StopProofRejected("Signature mismatch")
        if (type(body["version"]) is not int or body["version"]!=1
            or body["mailbox"]!=WRITERS[name]
            or type(body["epoch"]) is not int or body["epoch"]!=epoch
            or body["challenge"]!=challenge or body["phase"]!="quiescing"
            or body["synthetic_only"] is not True
            or type(body["pid"]) is not int or body["pid"]<=0
            or not isinstance(body["process_boot_id"],str)
            or len(body["process_boot_id"])<16
            or body["process_boot_id"]!=expected_boot_ids[name]
            or type(body["lock_generation"]) is not int
            or body["lock_generation"]!=lock_generation
            or type(body["active_smtp"]) is not int or body["active_smtp"]!=0
            or type(body["pending"]) is not int or body["pending"]!=0
            or type(body["delivery_unknown"]) is not int
            or body["delivery_unknown"]!=0):
            raise StopProofRejected("Writer not provably drained")
        observed_state=observed_pending[name]
        if (not isinstance(observed_state,dict)
            or set(observed_state)!={"pending","in_flight","delivery_unknown"}
            or any(type(v) is not int or v!=0 for v in observed_state.values())):
            raise StopProofRejected("Independent queue not drained")
        age=(now-_utc(body["issued_at_utc"])).total_seconds()
        if not 0<=age<=30:
            raise StopProofRejected("Expired or future stop proof")
    if observed!=set(WRITERS):
        raise StopProofRejected("Writer proof incomplete")
    if seen_challenges is not None:
        seen_challenges.add(challenge)
    return {"ok":True,"mode":"synthetic_only",
            "verified_writer_count":2,"epoch":epoch,
            "process_identity_proven_in_production":False,
            "shared_production_flock_proven":False,
            "crm_queue_atomicity_proven":False,
            "new_sender_authorized":False,
            "can_stop_4192":False,"can_send":False,
            "smtp_messages_sent":0}

def sign_fixture(body:dict,key:bytes):
    """Generate only mock evidence. Cannot be used for real sender keys."""
    if (not isinstance(body,dict) or set(body)!=FIELDS
        or body.get("synthetic_only") is not True
        or body.get("mailbox") not in WRITERS.values()
        or not isinstance(key,bytes) or len(key)!=32):
        raise StopProofRejected("Synthetic signing only")
    return {"body":dict(body),
            "signature":hmac.new(key,_canonical(body),hashlib.sha256).hexdigest()}
