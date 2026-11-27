"""M740: durable, owner- and revision-bound SMTP AUTH receipt, never a send grant.

Only the successful M738 web AUTH path records this signed, nonsecret fact.
Reading an old receipt is informational; it NEVER authorizes mail delivery.
"""
from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import re
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import multi_sales_smtp_settings_m736 as SETTINGS

DIRECTORY = "smtp_auth_receipts_m740"
FIELDS = {"version","account_id","owner_user_id","mailbox",
          "profile_revision","verified_at_utc","tls_verified","smtp_login_accepted"}
HEX64 = re.compile(r"[a-f0-9]{64}\Z")


class SMTPReceiptRefused(ValueError):
    pass


def _location(root:Path,spec,*,create:bool=False)->Path:
    SETTINGS._location(root,spec)  # Validate owner-specific slot and runtime.
    base=Path(root).absolute()
    folder=base/DIRECTORY
    if base.is_symlink() or folder.is_symlink():
        raise SMTPReceiptRefused("receipt_path_unsafe")
    if create:
        if not base.is_dir():
            raise SMTPReceiptRefused("receipt_storage_unavailable")
        try:folder.mkdir(mode=0o700,exist_ok=True)
        except OSError:
            raise SMTPReceiptRefused("receipt_storage_unavailable") from None
    if folder.exists():
        try:
            st=folder.stat()
            if not stat.S_ISDIR(st.st_mode) or stat.S_IMODE(st.st_mode)&0o077 or st.st_uid!=os.getuid():
                raise SMTPReceiptRefused("receipt_path_unsafe")
        except OSError:
            raise SMTPReceiptRefused("receipt_path_unsafe") from None
    path=folder/(spec.slot+".json")
    if path.is_symlink():
        raise SMTPReceiptRefused("receipt_path_unsafe")
    if path.exists():
        try:
            st=path.stat()
            if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode)&0o077 or st.st_uid!=os.getuid():
                raise SMTPReceiptRefused("receipt_path_unsafe")
        except OSError:
            raise SMTPReceiptRefused("receipt_path_unsafe") from None
    return path


def _bytes(data:dict)->bytes:
    return json.dumps(data,sort_keys=True,separators=(",",":"),ensure_ascii=True).encode()


def _sign(data:dict)->str:
    try:key=SETTINGS.VAULT.master_key(create=False)
    except SETTINGS.VAULT.VaultUnavailable:
        raise SMTPReceiptRefused("receipt_storage_unavailable") from None
    return hmac.new(key,b"lanjing:smtp-auth:receipt:m740:v1\0"+_bytes(data),hashlib.sha256).hexdigest()


def _valid(data,spec,revision)->bool:
    if not isinstance(data,dict) or set(data)!=FIELDS|{"signature"}:
        return False
    if (type(data["version"]) is not int or data["version"]!=1 or
        data["tls_verified"] is not True or data["smtp_login_accepted"] is not True):
        return False
    if not all(isinstance(data[k],str) for k in (
        "account_id","owner_user_id","mailbox","profile_revision",
        "verified_at_utc","signature")):
        return False
    if (data["account_id"]!=spec.account_id or data["owner_user_id"]!=spec.owner_user_id
        or data["mailbox"]!=spec.sender or data["profile_revision"]!=revision
        or not HEX64.fullmatch(data["profile_revision"])
        or not HEX64.fullmatch(data["signature"])):
        return False
    try:
        ts=datetime.strptime(data["verified_at_utc"],"%Y-%m-%dT%H:%M:%SZ")
        if ts.year<2026:return False
    except ValueError:
        return False
    return True


def status(db:Path,root:Path,actor:str,account_id:str)->dict:
    """Safe read-only status, fail closed when owner/settings/receipt change."""
    none={"smtp_authentication":"not_tested","smtp_auth_verified_at":None,
          "smtp_auth_proof_current":False,"smtp_messages_sent":0,"can_send":False}
    try:
        spec=SETTINGS.resolve_owner_spec(db,root,actor,account_id)
        data=SETTINGS._load(root,spec)
        if data is None:return none
        revision=SETTINGS._revision(data)
        path=_location(root,spec)
        if not path.exists():return none
        raw=path.read_bytes()
        if len(raw)>2048:return none
        payload=json.loads(raw)
        if not _valid(payload,spec,revision):return none
        signature=payload.pop("signature")
        if not hmac.compare_digest(signature,_sign(payload)):return none
        return {**none,"smtp_authentication":"verified",
                "smtp_auth_verified_at":payload["verified_at_utc"],
                "smtp_auth_proof_current":True}
    except (SETTINGS.SMTPSettingsRefused,SMTPReceiptRefused,OSError,
            ValueError,TypeError,UnicodeError):
        return none


def record_after_success(db:Path,root:Path,actor:str,account_id:str,
                         spec,revision:str)->dict:
    """Only call after authenticated M738 TLS+SMTP LOGIN success.

    Share M736's settings lock to serialize against password replacement.
    No SMTP network calls, customer reads, queue writes, or mail sends here.
    """
    if not isinstance(revision,str) or not HEX64.fullmatch(revision):
        raise SMTPReceiptRefused("settings_changed")
    if SETTINGS.resolve_owner_spec(db,root,actor,account_id)!=spec:
        raise SMTPReceiptRefused("account_changed")
    try:
        settings_dir,_=SETTINGS._location(root,spec)
        lock=settings_dir/(spec.slot+SETTINGS.LOCK_NAME)
        if lock.is_symlink():raise SMTPReceiptRefused("receipt_path_unsafe")
        fd=os.open(lock,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        temp=None
        try:
            st=os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode)&0o077
                    or st.st_uid!=os.getuid()):
                raise SMTPReceiptRefused("receipt_path_unsafe")
            fcntl.flock(fd,fcntl.LOCK_EX)
            if SETTINGS.resolve_owner_spec(db,root,actor,account_id)!=spec:
                raise SMTPReceiptRefused("account_changed")
            if SETTINGS._revision(SETTINGS._load(root,spec))!=revision:
                raise SMTPReceiptRefused("settings_changed")
            payload={
                "version":1,"account_id":spec.account_id,
                "owner_user_id":spec.owner_user_id,"mailbox":spec.sender,
                "profile_revision":revision,
                "verified_at_utc":datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "tls_verified":True,"smtp_login_accepted":True,
            }
            payload["signature"]=_sign(payload)
            path=_location(root,spec,create=True)
            with tempfile.NamedTemporaryFile(dir=path.parent,
                prefix=".m740-",delete=False) as stream:
                temp=Path(stream.name)
                os.fchmod(stream.fileno(),0o600)
                stream.write(_bytes(payload))
                stream.flush()
                os.fsync(stream.fileno())
            if path.is_symlink():raise SMTPReceiptRefused("receipt_path_unsafe")
            os.replace(temp,path)
            temp=None
            dirfd=os.open(path.parent,os.O_RDONLY)
            try:os.fsync(dirfd)
            finally:os.close(dirfd)
            return {"smtp_auth_verified_at":payload["verified_at_utc"],
                    "smtp_auth_proof_current":True}
        finally:
            if temp is not None:
                try:temp.unlink()
                except OSError:pass
            fcntl.flock(fd,fcntl.LOCK_UN)
            os.close(fd)
    except OSError:
        raise SMTPReceiptRefused("receipt_storage_unavailable") from None
