"""M6-64 signed two-ledger rehearsal protocol: fictional mailboxes ONLY.

Immutable personal mail requests and signed receipts. This module has NO
network, SMTP, Keychain, email body dispatch or production wiring. Its
deterministic synthetic HMAC keys are intentionally NOT production secrets.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time

import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_transport_m661 as TRANSPORT

DOMAIN=b"lanjing.mailhub.4193.synthetic.m664.v1\n"
OPS=frozenset({"enqueue","status","cancel","uncertain"})
HEX64=re.compile(r"[a-f0-9]{64}\Z")
EID=re.compile(r"EML-FICT-[A-Za-z0-9_-]{1,70}\Z")
NONCE=re.compile(r"[A-Za-z0-9_-]{16,64}\Z")
FIELDS=frozenset({"v","op","account_id","owner_user_id","sender","slot",
                  "email_id","approved_hash","send_at_beijing","issued_at","nonce"})
MAX_SKEW=30
MAX_CANONICAL=1500


class ProtocolError(ValueError):
    pass


def _key(spec:RUNTIME.RuntimeSpec,context:str)->bytes:
    if (not isinstance(spec,RUNTIME.RuntimeSpec) or
        not spec.sender.endswith("@example.test") or
        spec.slot!=RUNTIME.HUB._slot(spec.account_id,spec.sender)
        or context not in ("request","receipt")):
        raise ProtocolError("Synthetic protocol identity invalid")
    fake=TRANSPORT.synthetic_record(spec)
    return hmac.new(fake.secret.encode("ascii"),
                    DOMAIN+context.encode("ascii"),hashlib.sha256).digest()


def canonical(data:dict)->bytes:
    try:
        raw=json.dumps(data,sort_keys=True,ensure_ascii=True,
                       separators=(",",":"),allow_nan=False).encode("ascii")
    except (ValueError,TypeError,UnicodeError) as exc:
        raise ProtocolError("Noncanonical message data") from exc
    if len(raw)>MAX_CANONICAL:
        raise ProtocolError("Oversized protocol envelope")
    return raw


def _validate(spec,data:dict):
    if (not isinstance(data,dict) or set(data)!=FIELDS
        or type(data.get("v")) is not int or data["v"]!=1
        or data["op"] not in OPS
        or data["account_id"]!=spec.account_id
        or data["owner_user_id"]!=spec.owner_user_id
        or data["sender"]!=spec.sender
        or data["slot"]!=spec.slot
        or not isinstance(data["email_id"],str)
        or not EID.fullmatch(data["email_id"])
        or not isinstance(data["approved_hash"],str)
        or not HEX64.fullmatch(data["approved_hash"])
        or not isinstance(data["send_at_beijing"],str)
        or not 1<=len(data["send_at_beijing"])<=50
        or type(data["issued_at"]) is not int
        or not isinstance(data["nonce"],str)
        or not NONCE.fullmatch(data["nonce"])):
        raise ProtocolError("Wrong immutable mailbox or request identity")
    canonical(data)


def sign(spec,operation,email_id,approved_hash,send_at_beijing,
         *,issued_at=None,nonce=None)->dict:
    stamp=int(time.time()) if issued_at is None else issued_at
    if nonce is None:
        # Fixture-only deterministic nonce: no privilege to create actual
        # mail or authorize real user operations is ever derived from it.
        nonce=hashlib.sha256(
            f"m664:{spec.slot}:{email_id}:{stamp}".encode()).hexdigest()[:32]
    data={"v":1,"op":operation,"account_id":spec.account_id,
          "owner_user_id":spec.owner_user_id,"sender":spec.sender,
          "slot":spec.slot,"email_id":email_id,
          "approved_hash":approved_hash,"send_at_beijing":send_at_beijing,
          "issued_at":stamp,"nonce":nonce}
    _validate(spec,data)
    data["mac"]=hmac.new(_key(spec,"request"),canonical(data),
                         hashlib.sha256).hexdigest()
    return data


def verify(spec,envelope,*,operation=None,now=None)->dict:
    if not isinstance(envelope,dict) or set(envelope)!=FIELDS|{"mac"}:
        raise ProtocolError("Malformed request signature")
    data={k:v for k,v in envelope.items() if k!="mac"}
    _validate(spec,data)
    if operation is not None and data["op"]!=operation:
        raise ProtocolError("Wrong signed operation")
    stamp=int(time.time()) if now is None else int(now)
    if abs(stamp-data["issued_at"])>MAX_SKEW:
        raise ProtocolError("Expired signed request")
    mac=envelope["mac"]
    expected=hmac.new(_key(spec,"request"),canonical(data),
                      hashlib.sha256).hexdigest()
    if not isinstance(mac,str) or not hmac.compare_digest(mac,expected):
        raise ProtocolError("Signed request was modified")
    return data


RECEIPT_FIELDS=frozenset({"v","op","account_id","owner_user_id","slot",
    "email_id","approved_hash","send_at_beijing","state","revision",
    "replay","smtp_messages_sent","delivery_confirmed","can_send"})


def receipt(spec,request:dict,*,state:str,revision:int,replay:bool)->dict:
    if (request.get("account_id")!=spec.account_id or
        request.get("owner_user_id")!=spec.owner_user_id or
        request.get("slot")!=spec.slot or
        state not in ("queued","cancelled","delivery_unknown") or
        type(revision) is not int or revision<1 or type(replay) is not bool):
        raise ProtocolError("Invalid mailbox receipt source")
    data={"v":1,"op":request["op"],"account_id":spec.account_id,
          "owner_user_id":spec.owner_user_id,"slot":spec.slot,
          "email_id":request["email_id"],
          "approved_hash":request["approved_hash"],
          "send_at_beijing":request["send_at_beijing"],
          "state":state,"revision":revision,"replay":replay,
          "smtp_messages_sent":0,"delivery_confirmed":False,"can_send":False}
    data["mac"]=hmac.new(_key(spec,"receipt"),canonical(data),
                         hashlib.sha256).hexdigest()
    return data


def verify_receipt(spec,data:dict)->dict:
    if not isinstance(data,dict) or set(data)!=RECEIPT_FIELDS|{"mac"}:
        raise ProtocolError("Wrong receipt fields")
    unsigned={k:v for k,v in data.items() if k!="mac"}
    if (unsigned["v"]!=1 or unsigned["op"] not in OPS
        or unsigned["account_id"]!=spec.account_id
        or unsigned["owner_user_id"]!=spec.owner_user_id
        or unsigned["slot"]!=spec.slot
        or unsigned["state"] not in ("queued","cancelled","delivery_unknown")
        or not EID.fullmatch(str(unsigned["email_id"]))
        or not HEX64.fullmatch(str(unsigned["approved_hash"]))
        or type(unsigned["revision"]) is not int or unsigned["revision"]<1
        or type(unsigned["replay"]) is not bool
        or unsigned["smtp_messages_sent"]!=0
        or unsigned["delivery_confirmed"] is not False
        or unsigned["can_send"] is not False):
        raise ProtocolError("Receipt cannot attest any delivery")
    expected=hmac.new(_key(spec,"receipt"),canonical(unsigned),
                      hashlib.sha256).hexdigest()
    if not isinstance(data["mac"],str) or not hmac.compare_digest(
            data["mac"],expected):
        raise ProtocolError("Receipt signature invalid")
    return unsigned
