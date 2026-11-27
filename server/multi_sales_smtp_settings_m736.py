"""M737 owner-only SMTP settings, with private CRM-managed encrypted vault.

Single atomic JSON file contains NONSECRET metadata and AES-256-GCM
ciphertext, authenticated against current mailbox identity and SMTP fields.
Master key lives outside the CRM project. No Keychain or original 4192/4193
credentials are touched; no SMTP auth or outbound activation occurs here.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path

import multi_sales_mail_hub_credential_m662 as CREDENTIAL
import multi_sales_mail_hub_owner_enrollment_m735 as ENROLL
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_smtp_vault_m737 as VAULT

ROOT_NAME="smtp_profiles_m736"
VERSION=1
HOST=re.compile(r"(?=.{4,253}\Z)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+\Z")
PROFILE_KEYS={"version","account_id","owner_user_id","mailbox",
              "smtp_host","smtp_port","security","smtp_login"}
SEALED_KEYS={"vault_version","vault_nonce","vault_ciphertext"}
LOCK_NAME=".lock"


class SMTPSettingsRefused(ValueError):
    pass


def resolve_owner_spec(database:Path,runtime_root:Path,actor:str,
                       account_id:str):
    """Generic employee Vault enrollment; no legacy port or Keychain dependency.

    A newly created owner mailbox may be configured BEFORE it has an assigned
    physical IMAP/SMTP process. Actual transport is separately gated; config
    never grants send or IMAP permission. Historical M735 required the mailbox
    to be in Alex/Iris's two-entry physical-port map and thus rejected every
    new employee, even with a valid CRM owner binding.
    """
    try:
        identity=HUB.inspect_readonly(database,actor,account_id)
        spec=RUNTIME.spec_for(identity,runtime_root)
        CREDENTIAL.validate_spec(spec)
        if (spec.owner_user_id!=actor or spec.account_id!=account_id
                or RUNTIME._unsafe_path(spec.queue_path)
                or RUNTIME._unsafe_path(spec.control_path)
                or RUNTIME._read_control(spec) not in
                   ("unprovisioned","provisioned_inactive")):
            raise SMTPSettingsRefused("Employee-owned mailbox unavailable")
        return spec
    except (HUB.MailHubRegistryError,RUNTIME.RuntimeIsolationError,
            CREDENTIAL.CredentialAuthError,OSError,ValueError) as exc:
        raise SMTPSettingsRefused("Employee-owned mailbox unavailable") from exc


def _location(runtime_root:Path,spec,*,create:bool=False):
    try:CREDENTIAL.validate_spec(spec)
    except CREDENTIAL.CredentialAuthError as exc:
        raise SMTPSettingsRefused("Invalid mailbox namespace") from exc
    root=Path(runtime_root).absolute()
    directory=root/ROOT_NAME
    target=directory/(spec.slot+".json")
    if root.is_symlink() or directory.is_symlink() or target.is_symlink():
        raise SMTPSettingsRefused("Symlinked SMTP settings path forbidden")
    if create:
        if not root.is_dir():
            raise SMTPSettingsRefused("CRM runtime directory unavailable")
        try:directory.mkdir(mode=0o700,exist_ok=True)
        except OSError as exc:
            raise SMTPSettingsRefused("Settings folder unavailable") from exc
    if directory.exists():
        try:
            mode=directory.stat().st_mode
            if (not stat.S_ISDIR(mode) or stat.S_IMODE(mode)&0o077
                    or directory.stat().st_uid!=os.getuid()):
                raise SMTPSettingsRefused("Settings directory is not private")
        except OSError as exc:
            raise SMTPSettingsRefused("Settings directory unreadable") from exc
    if target.exists():
        try:
            mode=target.stat().st_mode
            if (not stat.S_ISREG(mode) or stat.S_IMODE(mode)&0o077
                    or target.stat().st_uid!=os.getuid()):
                raise SMTPSettingsRefused("Settings file is not private")
        except OSError as exc:
            raise SMTPSettingsRefused("Settings file unreadable") from exc
    return directory,target


def _record(spec,host,port,security,username):
    if (not all(isinstance(x,str) for x in (host,security,username))
            or not isinstance(port,int) or isinstance(port,bool)):
        raise SMTPSettingsRefused("Invalid SMTP field type")
    host=host.strip().lower()
    if (not HOST.fullmatch(host) or host.endswith((".local",".internal",".localhost"))
            or host.startswith(("localhost.","127.","0."))):
        raise SMTPSettingsRefused("SMTP server must be a public DNS hostname")
    if ((port,security) not in ((465,"ssl_tls"),(587,"starttls"))
            or username!=spec.sender):
        raise SMTPSettingsRefused("Port, TLS mode or sender login not authorized")
    return {
        "version":VERSION,"account_id":spec.account_id,
        "owner_user_id":spec.owner_user_id,"mailbox":spec.sender,
        "smtp_host":host,"smtp_port":port,
        "security":security,"smtp_login":username,
    }


def _load(runtime_root:Path,spec):
    _folder,path=_location(runtime_root,spec)
    if not path.exists():
        return None
    try:
        raw=path.read_bytes()
        # AES-GCM ciphertext is base64; valid UTF-8 authorization secrets
        # may occupy up to 4096 bytes before the encoding overhead.
        if len(raw)>10000:raise ValueError()
        data=json.loads(raw)
        if not isinstance(data,dict) or set(data)!=PROFILE_KEYS|SEALED_KEYS:
            raise ValueError()
        canonical=_record(spec,data["smtp_host"],data["smtp_port"],
                          data["security"],data["smtp_login"])
        if canonical!={k:data[k] for k in PROFILE_KEYS}:
            raise ValueError()
        return data
    except (OSError,ValueError,TypeError,UnicodeError) as exc:
        raise SMTPSettingsRefused("SMTP settings integrity unavailable") from exc


def _revision(data):
    if data is None:return None
    canonical=json.dumps(data,sort_keys=True,separators=(",",":")).encode()
    return hashlib.sha256(canonical).hexdigest()


def _aad(data:dict)->bytes:
    # Authenticated additional data binds encrypted secret to full metadata:
    # account, owner, mailbox, SMTP host, port, TLS mode, and SMTP login.
    return json.dumps({k:data[k] for k in sorted(PROFILE_KEYS)},
                      separators=(",",":"),sort_keys=True).encode("utf-8")


def view(runtime_root:Path,spec,*,reader=None):
    data=_load(runtime_root,spec)
    if data is None:
        presence="missing"
    else:
        try:
            # Verify the file, its external master key, and AES-GCM tag.
            # Decrypted contents are intentionally NOT returned or logged.
            VAULT.open_secret(data,_aad(data))
            presence="present"
        except VAULT.VaultUnavailable:
            presence="unavailable"
    return {
        "ok":True,"mailbox":spec.sender,
        "profile":({k:data[k] for k in
                     ("smtp_host","smtp_port","security","smtp_login")}
                   if data else None),
        "revision":_revision(data),
        "credential":presence,
        "credential_storage":"crm_encrypted_vault",
        "password_returned":False,
        "smtp_connection_tested":False,
        "outbound_enabled_by_settings":False,
        "can_send":False,
    }


def _write(runtime_root:Path,spec,data,expected_revision):
    directory,path=_location(runtime_root,spec,create=True)
    lock=directory/(spec.slot+LOCK_NAME)
    if lock.is_symlink():raise SMTPSettingsRefused("SMTP settings lock symlink forbidden")
    fd=None
    tmp=None
    try:
        fd=os.open(lock,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        if (stat.S_IMODE(os.fstat(fd).st_mode)&0o077 or
                os.fstat(fd).st_uid!=os.getuid()):
            raise SMTPSettingsRefused("SMTP lock is not private")
        fcntl.flock(fd,fcntl.LOCK_EX)
        current=_load(runtime_root,spec)
        if _revision(current)!=expected_revision:
            raise SMTPSettingsRefused("SMTP settings changed; refresh first")
        raw=json.dumps(data,sort_keys=True,ensure_ascii=True,
                       separators=(",",":")).encode()
        with tempfile.NamedTemporaryFile(
                dir=directory,prefix=".m736-",delete=False) as stream:
            tmp=Path(stream.name)
            os.fchmod(stream.fileno(),0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if path.is_symlink():raise SMTPSettingsRefused("SMTP destination changed")
        os.replace(tmp,path)
        tmp=None
        dirfd=os.open(directory,os.O_RDONLY)
        try:os.fsync(dirfd)
        finally:os.close(dirfd)
        return _revision(data)
    except OSError as exc:
        raise SMTPSettingsRefused("Private SMTP settings storage failed") from exc
    finally:
        if tmp is not None:
            try:tmp.unlink()
            except OSError:pass
        if fd is not None:
            fcntl.flock(fd,fcntl.LOCK_UN)
            os.close(fd)


def save(database:Path,runtime_root:Path,actor:str,account_id:str,
         payload:dict,*,reader=None,writer=None):
    """Write-only secret + non-secret config, with owner checked twice.

    All production writes happen only on an authenticated, one-time-CSRF
    browser POST; never from a background worker or engineering probe.
    """
    if not isinstance(payload,dict) or set(payload)!={
            "smtp_host","smtp_port","security","smtp_login",
            "password","credential_mode","expected_revision"}:
        raise SMTPSettingsRefused("Invalid SMTP settings fields")
    spec=resolve_owner_spec(database,runtime_root,actor,account_id)
    data=_record(spec,payload["smtp_host"],payload["smtp_port"],
                 payload["security"],payload["smtp_login"])
    revision=payload["expected_revision"]
    if revision is not None and (
            not isinstance(revision,str) or
            not re.fullmatch(r"[a-f0-9]{64}",revision)):
        raise SMTPSettingsRefused("Invalid profile version")
    current=_load(runtime_root,spec)
    if _revision(current)!=revision:
        raise SMTPSettingsRefused("SMTP settings changed; refresh first")
    # A missing/tampered master key or ciphertext must NEVER be silently
    # replaced with a new master key when an older encrypted profile exists.
    # This is essential for safe rotation and recovery after key loss.
    if current is not None:
        try:VAULT.open_secret(current,_aad(current))
        except VAULT.VaultUnavailable as exc:
            raise SMTPSettingsRefused("CRM encrypted credential vault unavailable") from exc
    presence="present" if current is not None else "missing"
    mode=payload["credential_mode"]
    password=payload["password"]
    if mode not in ("keep","create","replace") or not isinstance(password,str):
        raise SMTPSettingsRefused("Credential mode invalid")
    if mode=="keep":
        if password or current is None:
            raise SMTPSettingsRefused("Existing credential required")
    elif (presence=="present")!=(mode=="replace"):
        raise SMTPSettingsRefused("Encrypted credential state changed; refresh first")
    if mode!="keep" and (not 1<=len(password)<=1024 or
             "\x00" in password or "\r" in password or "\n" in password or
             not password.strip()):
        raise SMTPSettingsRefused("Invalid SMTP authorization password")
    # Revalidate active owner BEFORE any Keychain or JSON write.
    latest=resolve_owner_spec(database,runtime_root,actor,account_id)
    if latest!=spec:
        raise SMTPSettingsRefused("Mailbox owner changed")
    # Never allow injected writers or readers in the real service.
    if reader is not None or writer is not None:
        raise SMTPSettingsRefused("External credential provider not authorized")
    try:
        if mode=="keep":
            password=VAULT.open_secret(current,_aad(current))
        sealed=VAULT.seal(password,_aad(data))
    except VAULT.VaultUnavailable as exc:
        raise SMTPSettingsRefused("CRM encrypted credential vault unavailable") from exc
    # Single atomic write commits both metadata and encrypted password.
    # A failed write leaves the last successful bundle completely intact.
    if resolve_owner_spec(database,runtime_root,actor,account_id)!=spec:
        raise SMTPSettingsRefused("Mailbox owner changed during save")
    new_revision=_write(runtime_root,spec,{**data,**sealed},revision)
    return {"ok":True,"mailbox":spec.sender,
            "revision":new_revision,"credential":"present",
            "credential_storage":"crm_encrypted_vault",
            "password_returned":False,
            "smtp_connection_tested":False,
            "smtp_messages_sent":0,"can_send":False,
            "outbound_enabled_by_settings":False,
            "legacy_physical_credentials_unchanged":True}
