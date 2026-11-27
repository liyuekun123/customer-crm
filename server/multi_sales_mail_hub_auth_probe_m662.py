"""M6-62 private per-mailbox Keychain + IMAP/SMTP authentication-only probe.

This is NOT a mail transport or send grant. Only login, IMAP LIST and SMTP
NOOP are allowed. It cannot send, enqueue, fetch mail content or change
the process-global MAIL_USER/MAIL_PASS of Iris 4193 or Alex 4192.

Actual probes require a separately invoked one-shot diagnostic, never an
HTTP GET or a scheduled CRM worker. Legacy Alex must not be probed while
4192 is the live sender. All results exclude secrets and exception strings.
"""
from __future__ import annotations

import imaplib
import re
import smtplib
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME


HOST_IMAP="imap.hostinger.com"
HOST_SMTP="smtp.hostinger.com"
PORT_IMAP=993
PORT_SMTP=465
TIMEOUT_SECONDS=12
IRIS_LEGACY_KEYCHAIN="com.lanjing.crm.email.iris"


class MailAuthProbeError(ValueError):
    pass


@dataclass(frozen=True)
class KeychainRef:
    service:str
    account:str


def keychain_ref(spec:RUNTIME.RuntimeSpec,*,iris_compatibility:bool=False)->KeychainRef:
    """New employees use their immutable M6-59 descriptor.

    Old Iris can use its separately provisioned existing 4193 credential.
    Neither path can select the legacy 4192 Alex credential.
    """
    if not isinstance(spec,RUNTIME.RuntimeSpec):
        raise MailAuthProbeError("Invalid account runtime specification")
    if spec.sender==HUB.LEGACY_ALEX:
        raise MailAuthProbeError("Alex credential belongs to unchanged 4192")
    if iris_compatibility:
        if spec.sender!=HUB.IRIS:
            raise MailAuthProbeError("Iris compatibility is not transferable")
        return KeychainRef(IRIS_LEGACY_KEYCHAIN,HUB.IRIS)
    if not spec.keychain_service.startswith("com.lanjing.crm.mailhub.4193."):
        raise MailAuthProbeError("Unknown mailbox Keychain namespace")
    if spec.keychain_account!=spec.sender:
        raise MailAuthProbeError("Mailbox identity mismatch")
    return KeychainRef(spec.keychain_service,spec.sender)


class MacKeychainReader:
    """Read ONLY the specified account Keychain item, never enumerate secrets."""

    def __init__(self, *,platform:str|None=None, runner:Callable|None=None):
        self.platform=sys.platform if platform is None else platform
        self.runner=subprocess.run if runner is None else runner

    def read(self,ref:KeychainRef)->str:
        if self.platform!="darwin":
            raise MailAuthProbeError("macOS Keychain is required")
        if (not isinstance(ref,KeychainRef)
                or not re.fullmatch(r"[a-z0-9._%+-]+@[a-z0-9.-]+",ref.account)
                or not re.fullmatch(r"com\.lanjing\.crm\.[A-Za-z0-9._-]+",
                                    ref.service)
                or "\x00" in ref.account or "\x00" in ref.service):
            raise MailAuthProbeError("Invalid credential descriptor")
        try:
            result=self.runner(
                ["/usr/bin/security","find-generic-password",
                 "-s",ref.service,"-a",ref.account,"-w"],
                capture_output=True,text=True,check=False,timeout=10)
        except (OSError,subprocess.SubprocessError) as exc:
            raise MailAuthProbeError("Private Keychain access unavailable") from None
        if result.returncode!=0:
            raise MailAuthProbeError("Mailbox Keychain credential unavailable")
        secret=result.stdout.rstrip("\r\n")
        if not secret:
            raise MailAuthProbeError("Empty mailbox credential")
        return secret


def verify_one_shot(
    spec:RUNTIME.RuntimeSpec,
    *,
    secret_reader:MacKeychainReader,
    imap_cls:Callable=imaplib.IMAP4_SSL,
    smtp_cls:Callable=smtplib.SMTP_SSL,
    iris_compatibility:bool=False,
    account_check:Callable|None=None,
)->dict:
    """Never sends mail; never logs the secret, server text or exception detail.

    Caller must revalidate owner / 4193 route in its current read-only CRM DB.
    Fail closed on any connection problem. Probe does not mark mail as ready.
    """
    if account_check is None:
        raise MailAuthProbeError("Current CRM account ownership check required")
    account_check(spec)
    ref=keychain_ref(spec,iris_compatibility=iris_compatibility)
    password=secret_reader.read(ref)
    imap=None
    smtp=None
    imap_ok=False
    smtp_ok=False
    failed_stage=None
    try:
        try:
            imap=imap_cls(HOST_IMAP,PORT_IMAP,timeout=TIMEOUT_SECONDS)
            imap.login(spec.sender,password)
            status,_=imap.list()
            if status!="OK":
                raise MailAuthProbeError("IMAP status refused")
            imap_ok=True
        except Exception:
            failed_stage="imap"
        finally:
            if imap is not None:
                try:imap.logout()
                except Exception:pass
            imap=None
        if imap_ok:
            # Recheck user suspension/ownership before SMTP auth.
            account_check(spec)
            try:
                smtp=smtp_cls(HOST_SMTP,PORT_SMTP,timeout=TIMEOUT_SECONDS)
                smtp.login(spec.sender,password)
                code,_=smtp.noop()
                if code!=250:
                    raise MailAuthProbeError("SMTP readiness refused")
                smtp_ok=True
            except Exception:
                failed_stage="smtp"
            finally:
                if smtp is not None:
                    try:smtp.quit()
                    except Exception:
                        try:smtp.close()
                        except Exception:pass
                smtp=None
            if smtp_ok:
                # An account can be suspended during SMTP NOOP. Do not
                # return a stale positive readiness result.
                account_check(spec)
    finally:
        # Do not print, serialize, persist or put secrets in exceptions.
        password=None
    return {"ok":imap_ok and smtp_ok,"mailbox_id":spec.sender,
            "account_id":spec.account_id,"imap_authenticated":imap_ok,
            "smtp_authenticated":smtp_ok,
            "failed_stage":failed_stage,
            "probe_only":True,"outbound_enabled":False,
            "send_enabled":False,"emails_sent":0,"mail_read":False,
            "keychain_secret_logged":False,"crm_changed":False}


def checked_registration(database:Path,actor:str,account_id:str,
                         runtime_root:Path)->tuple[RUNTIME.RuntimeSpec,Callable]:
    """Bind a live 4193-only account; always refuse Alex's 4192 account."""
    def check(spec:RUNTIME.RuntimeSpec):
        row=HUB.inspect_readonly(database,actor,account_id)
        actual=RUNTIME.spec_for(row,runtime_root)
        if actual!=spec or spec.sender==HUB.LEGACY_ALEX:
            raise MailAuthProbeError("Mailbox account changed or is still using 4192")
        if row.get("current_transport_is_4193") is not True:
            raise MailAuthProbeError("Mailbox has not been assigned to 4193")
    row=HUB.inspect_readonly(database,actor,account_id)
    spec=RUNTIME.spec_for(row,runtime_root)
    check(spec)
    return spec,check
