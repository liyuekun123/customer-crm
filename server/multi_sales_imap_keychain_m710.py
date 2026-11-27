"""Read an IMAP attestation seed using native macOS Keychain APIs.

Keychain items created by Python's Security.framework caller may not allow
the separate `/usr/bin/security` binary to export their password without a
fresh user ACL approval. Use the native API in the same calling application;
never pass the seed through process argv, env, a file or stdout.
"""
from __future__ import annotations

import base64
import ctypes
import sys


class KeychainAccessError(RuntimeError):
    pass


def read_seed(service,account):
    if sys.platform!="darwin":
        raise KeychainAccessError("Native Keychain only works on macOS")
    security=ctypes.CDLL(
        "/System/Library/Frameworks/Security.framework/Security")
    find=security.SecKeychainFindGenericPassword
    find.argtypes=[ctypes.c_void_p,ctypes.c_uint32,ctypes.c_char_p,
                   ctypes.c_uint32,ctypes.c_char_p,
                   ctypes.POINTER(ctypes.c_uint32),
                   ctypes.POINTER(ctypes.c_void_p),ctypes.c_void_p]
    find.restype=ctypes.c_int32
    release=security.SecKeychainItemFreeContent
    release.argtypes=[ctypes.c_void_p,ctypes.c_void_p]
    release.restype=ctypes.c_int32
    svc=str(service).encode("ascii")
    acc=str(account).encode("ascii")
    length=ctypes.c_uint32(0)
    pointer=ctypes.c_void_p()
    code=find(None,len(svc),svc,len(acc),acc,
              ctypes.byref(length),ctypes.byref(pointer),None)
    if code==-25300:  # errSecItemNotFound
        return None
    if code!=0:
        raise KeychainAccessError(
            f"Keychain native access refused (OSStatus {code})")
    try:
        raw=ctypes.string_at(pointer,length.value)
    finally:
        release(None,pointer)
    try:
        seed=base64.b64decode(raw.strip(),validate=True)
    except (ValueError,TypeError) as exc:
        raise KeychainAccessError("Stored signing seed has invalid encoding") from exc
    if len(seed)!=32:
        raise KeychainAccessError("Stored signing seed has invalid length")
    return seed
