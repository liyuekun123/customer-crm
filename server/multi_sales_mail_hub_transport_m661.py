"""M6-61 account-bound IMAP/SMTP *connection contracts*, offline only.

The future 4193 worker must own its account's connection and credentials.
This module does NOT import smtplib, imaplib, socket, Keychain, os.environ,
or the legacy global Email MCP config. The only shipped backend is an
explicit synthetic in-memory backend, and its connections CANNOT send mail.
"""
from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass

import multi_sales_mail_hub_runtime_m659 as RUNTIME


class TransportIsolationError(ValueError):
    pass


@dataclass(frozen=True)
class CredentialIdentity:
    service:str
    account:str
    secret:str


class FakeCredentialProvider:
    """Opaque synthetic credential source; no real password/keychain access."""

    def __init__(self,records:dict[str,CredentialIdentity]):
        self._records=dict(records)

    def get(self,spec:RUNTIME.RuntimeSpec)->CredentialIdentity:
        record=self._records.get(spec.slot)
        if record is None or not isinstance(record,CredentialIdentity):
            raise TransportIsolationError("Mailbox credential not provisioned")
        if (not hmac.compare_digest(record.service,spec.keychain_service)
            or not hmac.compare_digest(record.account,spec.keychain_account)
            or not record.secret.startswith("synthetic-secret-")
            or len(record.secret)<30):
            raise TransportIsolationError("Credential differs from immutable mailbox")
        return record


class FakeIMAPConnection:
    def __init__(self,expected_account,expected_secret):
        self.expected_account=expected_account
        self.expected_secret=expected_secret
        self.logged_in=False
        self.closed=False

    def login(self,account,secret):
        if (self.closed or account!=self.expected_account
            or not hmac.compare_digest(secret,self.expected_secret)):
            raise TransportIsolationError("IMAP identity mismatch")
        self.logged_in=True

    def list(self):
        if not self.logged_in or self.closed:
            raise TransportIsolationError("IMAP session not authenticated")
        return ("OK",[b"INBOX"])

    def logout(self):
        self.closed=True


class FakeSMTPConnection:
    def __init__(self,expected_account,expected_secret):
        self.expected_account=expected_account
        self.expected_secret=expected_secret
        self.logged_in=False
        self.closed=False

    def login(self,account,secret):
        if (self.closed or account!=self.expected_account
            or not hmac.compare_digest(secret,self.expected_secret)):
            raise TransportIsolationError("SMTP identity mismatch")
        self.logged_in=True

    def noop(self):
        if not self.logged_in or self.closed:
            raise TransportIsolationError("SMTP session not authenticated")
        return (250,b"OK")

    def quit(self):
        self.closed=True


class FakeConnectionFactory:
    """Account-fixed, zero-network connection instances; never a SMTP sender."""

    def __init__(self,records:dict[str,CredentialIdentity]):
        self.records=dict(records)
        self.opens=[]

    def _identity(self,spec,credentials):
        stored=self.records.get(spec.slot)
        if stored is None or stored!=credentials:
            raise TransportIsolationError("Wrong mailbox transport context")
        return stored

    def imap(self,spec,credentials):
        cred=self._identity(spec,credentials)
        result=FakeIMAPConnection(cred.account,cred.secret)
        self.opens.append(("imap",spec.slot,result))
        return result

    def smtp(self,spec,credentials):
        cred=self._identity(spec,credentials)
        result=FakeSMTPConnection(cred.account,cred.secret)
        self.opens.append(("smtp",spec.slot,result))
        return result


def synthetic_record(spec:RUNTIME.RuntimeSpec)->CredentialIdentity:
    """Deterministic fake secret scoped to a fictional mailbox, NOT real."""
    if not spec.sender.endswith("@example.test"):
        raise TransportIsolationError("Real mailboxes cannot use fake credentials")
    secret="synthetic-secret-"+hashlib.sha256(
        ("m661|"+spec.slot+"|"+spec.sender).encode()).hexdigest()
    return CredentialIdentity(spec.keychain_service,spec.keychain_account,secret)


def probe(spec:RUNTIME.RuntimeSpec,provider:FakeCredentialProvider,
          factory:FakeConnectionFactory)->dict:
    """Probe IMAP LIST and SMTP NOOP only. Never send or fetch real mail."""
    if not spec.sender.endswith("@example.test"):
        raise TransportIsolationError("Only fictional account probes are allowed")
    credentials=provider.get(spec)
    imap=None
    smtp=None
    try:
        imap=factory.imap(spec,credentials)
        imap.login(spec.sender,credentials.secret)
        result=imap.list()
        if result[0]!="OK":
            raise TransportIsolationError("IMAP mock readiness rejected")
        smtp=factory.smtp(spec,credentials)
        smtp.login(spec.sender,credentials.secret)
        code,_=smtp.noop()
        if code!=250:
            raise TransportIsolationError("SMTP mock readiness rejected")
        return {"ok":True,"account_id":spec.account_id,"slot":spec.slot,
                "imap_authenticated":True,"smtp_authenticated":True,
                "transport":"mock_only","real_network_used":False,
                "smtp_messages_sent":0,"send_enabled":False}
    finally:
        if imap is not None:imap.logout()
        if smtp is not None:smtp.quit()
