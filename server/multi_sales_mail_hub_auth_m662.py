"""M6-62 isolated 4193 mailbox credential and IMAP/SMTP AUTH-only diagnostic.

NO send, read message, fetch attachment, schedule, sync, CRM write, or fallback
to the legacy 4192 or Iris credential service. The real backend is callable
only by the separately confirmed local command-line diagnostic, not the 4193
HTTP service or any of its schedulers.
"""
from __future__ import annotations

import sqlite3
import subprocess
import sys
import hmac
from dataclasses import dataclass
from contextlib import closing
from pathlib import Path
from typing import Callable

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME

HOST_IMAP="imap.hostinger.com"
HOST_SMTP="smtp.hostinger.com"
PORT_IMAP=993
PORT_SMTP=465
KEYCHAIN_BIN="/usr/bin/security"
ENDPOINT="http://127.0.0.1:4193"


class AuthDiagnosticError(ValueError):
    pass


def bound_auth_spec(database:Path,owner_id:str,account_id:str,
                    runtime_root:Path)->RUNTIME.RuntimeSpec:
    """Read-only CRM owner/profile check; NO mailbox enabled/send grant."""
    account=HUB.inspect_readonly(database,owner_id,account_id)
    spec=RUNTIME.spec_for(account,runtime_root)
    try:
        with closing(sqlite3.connect(Path(database).resolve().as_uri()+"?mode=ro",
                             timeout=5,uri=True)) as conn:
            conn.execute("PRAGMA query_only=ON")
            rows=conn.execute("""SELECT p.transport_key,p.status
                 FROM mailbox_transport_profiles p
                 WHERE p.mailbox_account_id=?""",(account_id,)).fetchall()
    except (OSError,sqlite3.Error) as exc:
        raise AuthDiagnosticError("Transport profile unavailable") from exc
    if len(rows)!=1 or rows[0][0]!=ENDPOINT:
        raise AuthDiagnosticError("Mailbox not bound to 4193")
    if spec.sender==HUB.LEGACY_ALEX:
        # Even an auth-only probe of Alex is deferred until the future
        # explicit migration stage; current production uses 4192.
        raise AuthDiagnosticError("Alex remains on 4192")
    if not spec.sender.endswith("@lanjingchemical.com"):
        raise AuthDiagnosticError("Unsupported formal sender domain")
    return spec


@dataclass(frozen=True)
class SecretDescriptor:
    service:str
    account:str


def descriptor(spec:RUNTIME.RuntimeSpec)->SecretDescriptor:
    # New 4193 service names are derived only from account_id+sender. Neither
    # legacy Alex nor legacy Iris Keychain identities are used as fallback.
    expected_slot=HUB._slot(spec.account_id,spec.sender)
    if (spec.slot!=expected_slot
        or spec.keychain_service!="com.lanjing.crm.mailhub.4193."+expected_slot[:32]
        or spec.keychain_account!=spec.sender
        or spec.sender==HUB.LEGACY_ALEX):
        raise AuthDiagnosticError("Forbidden mailbox credential descriptor")
    return SecretDescriptor(spec.keychain_service,spec.sender)


class MacKeychainReader:
    """Explicit local-only, password never returned in user-visible result."""
    def __init__(self,*,runner=None,platform=None):
        self.runner=runner or subprocess.run
        self.platform=sys.platform if platform is None else platform

    def load(self,spec:RUNTIME.RuntimeSpec)->str:
        name=descriptor(spec)
        if self.platform!="darwin":
            raise AuthDiagnosticError("macOS Keychain required")
        try:
            result=self.runner([KEYCHAIN_BIN,"find-generic-password",
                "-s",name.service,"-a",name.account,"-w"],
                capture_output=True,text=True,timeout=10,check=False)
        except (OSError,subprocess.SubprocessError):
            # Never chain exceptions that may embed a Keychain response.
            raise AuthDiagnosticError("Mailbox credential unavailable") from None
        password=(result.stdout or "").rstrip("\r\n") if result.returncode==0 else ""
        if not password:
            raise AuthDiagnosticError("Mailbox credential unavailable")
        return password


class HostingerAuthOnlyFactory:
    """Creates TLS sessions on trusted Hostinger hosts, never sends mail."""
    def __init__(self,*,imap_cls=None,smtp_cls=None,ssl_context_factory=None):
        # Import on use to avoid any import side effects in the 4193 router.
        import imaplib
        import smtplib
        import ssl
        self.imap_cls=imap_cls or imaplib.IMAP4_SSL
        self.smtp_cls=smtp_cls or smtplib.SMTP_SSL
        self.ssl_context_factory=ssl_context_factory or ssl.create_default_context

    def imap(self):
        return self.imap_cls(HOST_IMAP,PORT_IMAP,
              ssl_context=self.ssl_context_factory(),timeout=12)

    def smtp(self):
        return self.smtp_cls(HOST_SMTP,PORT_SMTP,
              context=self.ssl_context_factory(),timeout=12)


def _close(session,method):
    if session is None:return
    try:getattr(session,method)()
    except Exception:
        if method=="quit":
            try:session.close()
            except Exception:pass


def verify_auth_only(spec:RUNTIME.RuntimeSpec,reader:MacKeychainReader,
                     factory:HostingerAuthOnlyFactory,*,confirmed:bool=False,
                     account_check:Callable|None=None)->dict:
    """IMAP LOGIN/LIST; SMTP AUTH/NOOP. No message operations anywhere."""
    if not confirmed:
        raise AuthDiagnosticError("Explicit local auth-only confirmation required")
    descriptor(spec)
    if not spec.sender.endswith("@lanjingchemical.com"):
        raise AuthDiagnosticError("Only formal Lanjing mailbox AUTH is supported")
    if account_check is not None:
        account_check(spec)
    secret=reader.load(spec)
    imap=None
    smtp=None
    try:
        try:
            imap=factory.imap()
            imap.login(spec.sender,secret)
            status,_=imap.list()
            if status!="OK":
                raise AuthDiagnosticError("IMAP folder listing failed")
        except Exception:
            raise AuthDiagnosticError("IMAP authentication failed") from None
        # An admin can revoke a binding during IMAP LIST. Do not proceed to
        # SMTP AUTH with a stale owner identity.
        if account_check is not None:
            account_check(spec)
        try:
            smtp=factory.smtp()
            smtp.login(spec.sender,secret)
            status,_=smtp.noop()
            if status!=250:
                raise AuthDiagnosticError("SMTP NOOP failed")
        except Exception:
            raise AuthDiagnosticError("SMTP authentication failed") from None
        # AUTH success is never an outbound grant. Re-check owner before
        # returning even a read-only positive status.
        if account_check is not None:
            account_check(spec)
        return {"ok":True,"mailbox_id":spec.sender,"account_id":spec.account_id,
                "imap_authenticated":True,"smtp_authenticated":True,
                "checked_operations":["IMAP LOGIN","IMAP LIST",
                                      "SMTP AUTH","SMTP NOOP"],
                "mail_read":False,"mail_sent":False,
                "crm_changed":False,"outbound_enabled":False,
                "send_authorized":False}
    finally:
        _close(imap,"logout")
        _close(smtp,"quit")
        secret=None


def diagnose(database:Path,owner_id:str,account_id:str,runtime_root:Path,
             *,reader=None,factory=None,confirmed:bool=False)->dict:
    if not confirmed:
        raise AuthDiagnosticError("Local confirmation required")
    spec=bound_auth_spec(database,owner_id,account_id,runtime_root)
    def current_account(candidate):
        actual=bound_auth_spec(database,owner_id,account_id,runtime_root)
        if (actual!=candidate or
            not hmac.compare_digest(actual.slot,candidate.slot)):
            raise AuthDiagnosticError("Mailbox identity changed during probe")
    return verify_auth_only(spec,reader or MacKeychainReader(),
                            factory or HostingerAuthOnlyFactory(),
                            confirmed=confirmed,account_check=current_account)
