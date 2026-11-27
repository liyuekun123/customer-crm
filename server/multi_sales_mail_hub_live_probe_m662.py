"""M6-62 — one-account, one-shot macOS Keychain + TLS auth-only probe.

This module is NOT an email sender. It has no queue, scheduler, message
rendering, SMTP send, IMAP mailbox fetch, or outbound release. Each call
must be scoped to one fresh, formally owned CRM mailbox, and must run in
its own short-lived process. Alex's live 4192 credential is NEVER read.

Real network use is explicitly opt-in and limited to IMAP SSL login/LIST
and SMTP SSL login/NOOP with host certificate verification.
"""
from __future__ import annotations

import hmac
import imaplib
import os
import smtplib
import sqlite3
import ssl
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME

IRIS_EXISTING_KEYCHAIN_SERVICE="com.lanjing.crm.email.iris"
REAL_PROBE_GATE="LANJING_MAILHUB_M662_REAL_PROBE_ALLOWED"
IMAP_HOST="imap.hostinger.com"
SMTP_HOST="smtp.hostinger.com"
IMAP_PORT=993
SMTP_PORT=465
TIMEOUT=12


class ProbeRefused(ValueError):
    """No secrets in rejection messages; callers must not serialize exceptions."""
    pass


@dataclass(frozen=True)
class KeychainRef:
    service:str
    account:str
    slot:str


def ref_for(spec:RUNTIME.RuntimeSpec,*,existing_iris:bool=False)->KeychainRef:
    """Exactly one service+account; no global env mailbox switching.

    Existing Iris credential is grandfathered for read-only authentication
    *only*, not copied or migrated. All future staff use unique M6-59
    per-account Keychain service. Never touch Alex's 4192 credential.
    """
    if spec.sender==HUB.LEGACY_ALEX:
        raise ProbeRefused("Legacy 4192 mailbox excluded from 4193 credential probes")
    if not spec.sender.endswith("@lanjingchemical.com"):
        raise ProbeRefused("Not an authorized Lanjing mailbox domain")
    if existing_iris:
        if spec.sender!=HUB.IRIS:
            raise ProbeRefused("Legacy Keychain service belongs only to Iris")
        return KeychainRef(IRIS_EXISTING_KEYCHAIN_SERVICE,spec.sender,spec.slot)
    if not spec.keychain_service.startswith("com.lanjing.crm.mailhub.4193."):
        raise ProbeRefused("Nonisolated Keychain credential reference")
    return KeychainRef(spec.keychain_service,spec.sender,spec.slot)


class MacOSKeychainSource:
    """Retrieve secret ONLY inside the account's short-lived worker process."""

    def __init__(self,*,runner=subprocess.run,platform=None):
        self.runner=runner
        self.platform=sys.platform if platform is None else platform

    def read(self,ref:KeychainRef)->str:
        if self.platform!="darwin":
            raise ProbeRefused("Keychain available on macOS only")
        if (not ref.service.startswith("com.lanjing.crm.")
            or not ref.account.endswith("@lanjingchemical.com")
            or not isinstance(ref.slot,str) or len(ref.slot)!=64):
            raise ProbeRefused("Invalid owner-specific Keychain reference")
        # Keychain reads can fail or require an interactive confirmation;
        # never retry in a loop, print stderr, or disclose stdout.
        try:
            response=self.runner(
                ["/usr/bin/security","find-generic-password","-s",
                 ref.service,"-a",ref.account,"-w"],
                capture_output=True,text=True,check=False,timeout=10)
        except (OSError,subprocess.SubprocessError) as exc:
            raise ProbeRefused("Account Keychain lookup unavailable") from None
        if response.returncode!=0:
            raise ProbeRefused("Account Keychain entry is not accessible")
        password=response.stdout.rstrip("\r\n")
        if not password:
            raise ProbeRefused("Account Keychain entry is empty")
        return password


def _current_identity(database:Path,actor:str,account_id:str,
                      runtime_root:Path)->RUNTIME.RuntimeSpec:
    owner=HUB.inspect_readonly(database,actor,account_id)
    spec=RUNTIME.spec_for(owner,runtime_root)
    # Re-read before network auth. It is forbidden for even a malicious
    # caller to use real Alex's old 4192 credential through 4193.
    ref_for(spec)
    return spec


def verify_imap_smtp_auth(spec:RUNTIME.RuntimeSpec,secret:str,
                          *,imap_cls=None,smtp_cls=None)->dict:
    """Only login + LIST / NOOP; always closes both sockets.

    Uses stdlib TLS verification for pinned named hosts. A fake constructor
    may be injected for tests (no network). No SMTP sendmail method called.
    """
    ref_for(spec)
    if not isinstance(secret,str) or not secret:
        raise ProbeRefused("Mailbox credential missing")
    # Both use named Hostinger endpoints rather than IP substitution,
    # HTTPS proxies, arbitrary CRM URLs, or 4192 endpoint fallback.
    if imap_cls is None:imap_cls=imaplib.IMAP4_SSL
    if smtp_cls is None:smtp_cls=smtplib.SMTP_SSL
    imap=None
    smtp=None
    try:
        imap=imap_cls(IMAP_HOST,IMAP_PORT,ssl_context=ssl.create_default_context(),
                      timeout=TIMEOUT)
        imap.login(spec.sender,secret)
        status,_=imap.list()
        if status!="OK":
            raise ProbeRefused("IMAP authentication readiness failed")
        smtp=smtp_cls(SMTP_HOST,SMTP_PORT,
                      context=ssl.create_default_context(),timeout=TIMEOUT)
        smtp.login(spec.sender,secret)
        status,_=smtp.noop()
        if status!=250:
            raise ProbeRefused("SMTP authentication readiness failed")
        return {"ok":True,"account_id":spec.account_id,"owner_user_id":spec.owner_user_id,
                "mailbox_id":spec.sender,"hub_port":4193,
                "imap_authenticated":True,"smtp_authenticated":True,
                "auth_only":True,"connection_closed_after_probe":True,
                "outbound_enabled":False,"send_enabled":False,
                "smtp_messages_sent":0,"imap_messages_fetched":0}
    except Exception:
        # Don't expose third-party errors which can contain server responses
        # or even parts of a credential in an unexpected library exception.
        raise ProbeRefused("Mail server authentication probe failed") from None
    finally:
        if imap is not None:
            try:imap.logout()
            except Exception:pass
        if smtp is not None:
            try:smtp.quit()
            except Exception:
                try:smtp.close()
                except Exception:pass


def one_shot_probe(database:Path,actor:str,account_id:str,runtime_root:Path,
                   *,keychain_source=None,imap_cls=None,smtp_cls=None,
                   existing_iris:bool=False,enable_real:bool=False)->dict:
    """Single-account probe. Gated at BOTH explicit arg and process env.

    No mail may be sent even if an administrator accidentally enables this
    flag, as this code exposes only login/LIST/NOOP and no email client API.
    """
    if not (enable_real and os.environ.get(REAL_PROBE_GATE)=="1"):
        raise ProbeRefused("Real mailbox authentication probe not commissioned")
    if not Path(database).is_file():
        raise ProbeRefused("CRM registry unavailable")
    spec=_current_identity(database,actor,account_id,runtime_root)
    reference=ref_for(spec,existing_iris=existing_iris)
    source=keychain_source or MacOSKeychainSource()
    credential=source.read(reference)
    try:
        # Check for an owner revocation BEFORE opening an IMAP socket, too.
        checked=_current_identity(database,actor,account_id,runtime_root)
        if checked!=spec:
            raise ProbeRefused("Mail account identity changed")
        result=verify_imap_smtp_auth(spec,credential,
                                    imap_cls=imap_cls,smtp_cls=smtp_cls)
    finally:
        # CPython cannot guarantee zeroing immutable strings, so the
        # supported production boundary is one short-lived OS process.
        credential=None
    return result
