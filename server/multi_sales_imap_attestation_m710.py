"""M710: account-bound, nonce-bound Ed25519 IMAP scan attestation.

The *physical mailbox bridge* signs its successful IMAP scan response using
a private key kept outside the CRM DB/repository. The CRM holds only a pinned
public key. This attests to the mailbox bridge's observation, NOT a signature
issued by Hostinger/the remote IMAP server.

No signing happens on the CRM verifier side. Unsigned legacy scans are never
called authenticated; policy can enforce signed receipt per configured account.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import time
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey, Ed25519PublicKey,
)

VERSION="m710-ed25519-imap-scan-v1"
MAX_AGE=120
NONCE_PATTERN=re.compile(r"^[A-Za-z0-9_-]{25,96}$")
MAILBOX_PATTERN=re.compile(r"^[a-z0-9._%+\-]+@lanjingchemical\.com$")


class AttestationError(ValueError):
    pass


def nonce():
    return secrets.token_urlsafe(32)


def _canonical(data):
    return json.dumps(data,sort_keys=True,separators=(",",":"),
                      ensure_ascii=False,allow_nan=False).encode("utf-8")


def _hash(data):
    return hashlib.sha256(_canonical(data)).hexdigest()


def public_key_b64(private_seed):
    private=Ed25519PrivateKey.from_private_bytes(private_seed)
    pub=private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return base64.b64encode(pub).decode("ascii")


def key_id(public_b64):
    return hashlib.sha256(base64.b64decode(public_b64,validate=True)).hexdigest()[:20]


def _message(*,data,account_id,mailbox_id,endpoint,request_nonce,folder,
             after_uid,issued_at=None):
    if (not isinstance(data,dict) or data.get("ok") is not True
        or not isinstance(data.get("records"),list)
        or not isinstance(account_id,str) or not account_id
        or not isinstance(mailbox_id,str) or
        not MAILBOX_PATTERN.fullmatch(mailbox_id)
        or endpoint not in ("/imap/replies","/imap/bounces")
        or not isinstance(request_nonce,str) or
        not NONCE_PATTERN.fullmatch(request_nonce)
        or not isinstance(folder,str) or not folder or
        len(folder)>255 or any(c in folder for c in "\x00\r\n")):
        raise AttestationError("IMAP 签发参数缺少有效绑定")
    validity=str(data.get("uidvalidity") or "")
    if not validity or len(validity)>128:
        raise AttestationError("IMAP 签发数据没有有效 UIDVALIDITY")
    if (str(data.get("folder") or "")!=folder or
        type(data.get("after_uid")) is not int or
        data["after_uid"]!=int(after_uid) or
        int(after_uid)<0):
        raise AttestationError("IMAP 服务返回的文件夹或扫描游标与请求不符")
    return {
        "version":VERSION,"account_id":account_id,"mailbox_id":mailbox_id,
        "endpoint":endpoint,"request_nonce":request_nonce,
        "folder":folder,"after_uid":int(after_uid),
        "uidvalidity":validity,
        "scan_sha256":_hash(data),
        "issued_at":int(time.time() if issued_at is None else issued_at),
    }


def sign_scan(data,*,private_seed,account_id,mailbox_id,endpoint,request_nonce,
              folder,after_uid,issued_at=None):
    """Sign a scan only in the independently authenticated mailbox bridge."""
    if "attestation" in data:
        raise AttestationError("Already attested scan")
    message=_message(
        data=data,account_id=account_id,mailbox_id=mailbox_id,
        endpoint=endpoint,request_nonce=request_nonce,folder=folder,
        after_uid=after_uid,issued_at=issued_at)
    key=Ed25519PrivateKey.from_private_bytes(private_seed)
    pub=public_key_b64(private_seed)
    signature=base64.b64encode(key.sign(_canonical(message))).decode("ascii")
    return {**data,"attestation":{
        **message,"key_id":key_id(pub),"signature":signature}}


def verify_scan(data,*,public_b64,expected_account_id,expected_mailbox_id,
                endpoint,request_nonce,folder,after_uid,now=None):
    if not isinstance(data,dict) or not isinstance(data.get("attestation"),dict):
        raise AttestationError("IMAP 服务没有返回签名见证")
    proof=data["attestation"]
    unsigned={k:v for k,v in data.items() if k!="attestation"}
    claimed={k:v for k,v in proof.items()
             if k not in ("signature","key_id")}
    expected=_message(
        data=unsigned,account_id=expected_account_id,
        mailbox_id=expected_mailbox_id.lower(),endpoint=endpoint,
        request_nonce=request_nonce,folder=folder,after_uid=after_uid,
        issued_at=proof.get("issued_at"))
    if claimed!=expected:
        raise AttestationError("IMAP 收件签名绑定不匹配或内容被修改")
    timestamp=proof.get("issued_at")
    clock=int(time.time() if now is None else now)
    if not isinstance(timestamp,int) or isinstance(timestamp,bool) or abs(clock-timestamp)>MAX_AGE:
        raise AttestationError("IMAP 签名见证已过期或来自未来")
    if proof.get("key_id")!=key_id(public_b64):
        raise AttestationError("IMAP 签名密钥未被 CRM 固定信任")
    try:
        signature=base64.b64decode(proof.get("signature",""),validate=True)
        pub=Ed25519PublicKey.from_public_bytes(
            base64.b64decode(public_b64,validate=True))
        pub.verify(signature,_canonical(expected))
    except (InvalidSignature,ValueError,TypeError) as exc:
        raise AttestationError("IMAP 收件见证验签失败") from exc
    return {"verified":True,"key_id":proof["key_id"],"issued_at":timestamp,
            "version":VERSION}


def load_pin(path,account_id):
    """Public keys only; never fetch private keys from the CRM process."""
    if not path:
        return None
    file=Path(path)
    if not file.is_file():
        return None
    record=json.loads(file.read_text(encoding="utf-8"))
    if record.get("version")!=VERSION:
        raise AttestationError("IMAP 可信公钥版本不兼容")
    value=(record.get("accounts") or {}).get(account_id)
    if value is None:
        return None
    if not isinstance(value,str):
        raise AttestationError("IMAP 可信公钥格式错误")
    try:
        if len(base64.b64decode(value,validate=True))!=32:
            raise ValueError("not ed25519")
    except (ValueError,TypeError) as exc:
        raise AttestationError("IMAP 可信公钥格式错误") from exc
    return value


def signing_required(path,account_id):
    """A public, explicit per-account cutover policy, independent of secrets."""
    if not path or not Path(path).is_file():
        return False
    record=json.loads(Path(path).read_text(encoding="utf-8"))
    if record.get("version")!=VERSION:
        raise AttestationError("IMAP 可信公钥策略版本不兼容")
    required=record.get("required_accounts",[])
    if not isinstance(required,list) or any(
            not isinstance(item,str) for item in required):
        raise AttestationError("IMAP 强制验签账户策略格式错误")
    return account_id in required
