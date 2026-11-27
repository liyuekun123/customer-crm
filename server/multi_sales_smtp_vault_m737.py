"""M737 per-employee CRM-managed encrypted SMTP credential vault.

The vault uses AES-256-GCM with authenticated mailbox/transport metadata.
No macOS Keychain. A randomly generated application key is kept OUTSIDE
the CRM project in the signed-in service user's private Application Support
directory. The key and ciphertext are never sent to a browser or logged.

This does not authorize SMTP login, send or delivery migration.
"""
from __future__ import annotations

import base64
import os
import stat
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class VaultUnavailable(ValueError):
    pass


def key_directory() -> Path:
    return Path.home() / "Library" / "Application Support" / "LanjingCRM" / "SMTPVault"


def _key_file(*,create:bool) -> Path:
    root=key_directory()
    # Do not follow symlinked vault directory or key file.
    if root.is_symlink():
        raise VaultUnavailable("Private credential vault directory is unsafe")
    if create:
        try:
            root.mkdir(parents=True,mode=0o700,exist_ok=True)
        except OSError as exc:
            raise VaultUnavailable("Private credential vault directory unavailable") from exc
    if root.exists():
        current=root.stat()
        if (not stat.S_ISDIR(current.st_mode)
                or stat.S_IMODE(current.st_mode)&0o077
                or current.st_uid!=os.getuid()):
            raise VaultUnavailable("Private credential vault permissions unsafe")
    target=root/"smtp_master_key_v1.bin"
    if target.is_symlink():
        raise VaultUnavailable("Private credential vault key symlink forbidden")
    return target


def _read_key(path:Path) -> bytes:
    try:
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
        try:
            info=os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode)
                    or stat.S_IMODE(info.st_mode)&0o077
                    or info.st_uid!=os.getuid()
                    or info.st_size!=32):
                raise VaultUnavailable("Private credential vault key unsafe")
            secret=os.read(fd,33)
            if len(secret)!=32:
                raise VaultUnavailable("Private credential vault key invalid")
            return secret
        finally:os.close(fd)
    except (OSError,ValueError) as exc:
        raise VaultUnavailable("Private credential vault key unavailable") from exc


def master_key(*,create:bool=False) -> bytes:
    path=_key_file(create=create)
    if create:
        try:
            fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        except FileExistsError:
            pass
        except OSError as exc:
            raise VaultUnavailable("Private credential vault key creation failed") from exc
        else:
            # Atomic creation + full write + fsync: never silently replace
            # a key used to encrypt existing employee passwords.
            try:
                key=os.urandom(32)
                if os.write(fd,key)!=32:
                    raise VaultUnavailable("Private credential vault key write failed")
                os.fsync(fd)
            finally:os.close(fd)
    return _read_key(path)


def _decode_ascii(value:str,expected_min:int,expected_max:int) -> bytes:
    if (not isinstance(value,str) or len(value)>expected_max*2
            or len(value)<expected_min):
        raise VaultUnavailable("Encrypted credential format invalid")
    try:data=base64.b64decode(value,validate=True)
    except (ValueError,base64.binascii.Error):
        raise VaultUnavailable("Encrypted credential format invalid") from None
    if not expected_min<=len(data)<=expected_max:
        raise VaultUnavailable("Encrypted credential format invalid")
    return data


def seal(secret:str,associated_data:bytes,*,key:bytes|None=None) -> dict:
    if (not isinstance(secret,str) or not 1<=len(secret)<=1024
            or any(c in secret for c in ("\x00","\r","\n"))
            or not secret.strip()):
        raise VaultUnavailable("Invalid SMTP authorization password")
    raw=secret.encode("utf-8")
    if len(raw)>4096:
        raise VaultUnavailable("Invalid SMTP authorization password")
    master=master_key(create=True) if key is None else key
    nonce=os.urandom(12)
    ciphertext=AESGCM(master).encrypt(nonce,raw,associated_data)
    return {
        "vault_version":1,
        "vault_nonce":base64.b64encode(nonce).decode("ascii"),
        "vault_ciphertext":base64.b64encode(ciphertext).decode("ascii"),
    }


def open_secret(data:dict,associated_data:bytes,*,key:bytes|None=None) -> str:
    if not isinstance(data,dict) or data.get("vault_version")!=1:
        raise VaultUnavailable("Encrypted credential version invalid")
    nonce=_decode_ascii(data.get("vault_nonce"),12,12)
    ciphertext=_decode_ascii(data.get("vault_ciphertext"),17,4112)
    master=master_key(create=False) if key is None else key
    try:
        raw=AESGCM(master).decrypt(nonce,ciphertext,associated_data)
        value=raw.decode("utf-8")
        if (not 1<=len(value)<=1024 or
                any(c in value for c in ("\x00","\r","\n"))):
            raise ValueError()
        return value
    except (InvalidTag,UnicodeError,ValueError):
        raise VaultUnavailable("Encrypted SMTP credential integrity failed") from None
