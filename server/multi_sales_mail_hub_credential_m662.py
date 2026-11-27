"""Per-account authentication-only adapter; never an outbound mail engine.

This module is not imported by production 4192/4193 and has no HTTP route.
It only authenticates and returns a bounded status. No sending/fetching.
"""
from __future__ import annotations

import imaplib
import hmac
import re
import smtplib
import ssl
import subprocess
import sys
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME

KEYCHAIN_PREFIX="com.lanjing.crm.mailhub.4193."
IMAP_HOST="imap.hostinger.com"
SMTP_HOST="smtp.hostinger.com"
TIMEOUT=12


class CredentialAuthError(ValueError):
    pass


def validate_spec(spec):
    if (not isinstance(spec,RUNTIME.RuntimeSpec)
        or not HUB.IDS.fullmatch(spec.account_id)
        or not HUB.USERS.fullmatch(spec.owner_user_id)
        or not re.fullmatch(r"[a-f0-9]{64}",spec.slot)
        or not hmac.compare_digest(spec.slot,HUB._slot(spec.account_id,spec.sender))
        or spec.sender!=spec.sender.lower() or spec.sender.count("@")!=1
        or spec.keychain_service!=KEYCHAIN_PREFIX+spec.slot[:32]
        or spec.keychain_account!=spec.sender
        or not isinstance(spec.control_path,Path)
        or not isinstance(spec.queue_path,Path)
        or spec.control_path.name!=RUNTIME.METADATA
        or spec.queue_path.name!=RUNTIME.QUEUE_FILE
        or spec.control_path.parent!=spec.queue_path.parent
        or spec.control_path.parent.name!=spec.slot
        or spec.control_path.parent.parent.name!=RUNTIME.ROOT_NAME
        or RUNTIME._unsafe_path(spec.control_path)):
        raise CredentialAuthError("mailbox_identity_invalid")


def owner_spec(database,actor,account_id,root):
    try:
        account=HUB.inspect_readonly(database,actor,account_id)
        # Never authenticate the legacy 4192 account through the new 4193
        # credential namespace before an explicit transport cutover.
        if not account["current_transport_is_4193"]:
            raise CredentialAuthError("mailbox_not_on_4193")
        spec=RUNTIME.spec_for(account,root)
        validate_spec(spec)
        return spec
    except (HUB.MailHubRegistryError,RUNTIME.RuntimeIsolationError,
            CredentialAuthError):
        raise CredentialAuthError("mailbox_unauthorized") from None


class KeychainReader:
    """Fixed service and account, never a shared password fallback."""
    def __init__(self,*,runner=None,platform=None):
        self.runner=runner if runner is not None else subprocess.run
        self.platform=platform if platform is not None else sys.platform

    def read(self,spec):
        validate_spec(spec)
        if self.platform!="darwin":
            raise CredentialAuthError("macos_required")
        try:
            response=self.runner([
                "/usr/bin/security","find-generic-password",
                "-s",spec.keychain_service,
                "-a",spec.keychain_account,"-w"],
                capture_output=True,check=False,timeout=10)
        except (OSError,subprocess.SubprocessError):
            raise CredentialAuthError("keychain_unavailable") from None
        if response.returncode!=0:
            raise CredentialAuthError("keychain_unavailable")
        data=response.stdout
        if not isinstance(data,bytes) or not data or len(data)>4096:
            raise CredentialAuthError("keychain_invalid") from None
        if data.endswith(b"\r\n"):data=data[:-2]
        elif data.endswith(b"\n"):data=data[:-1]
        try:secret=data.decode("utf-8")
        except UnicodeError:raise CredentialAuthError("keychain_invalid") from None
        if not secret or "\x00" in secret:
            raise CredentialAuthError("keychain_invalid")
        return secret


class AuthOnlyConnections:
    """TLS verified IMAP login/LIST + SMTP login/NOOP, no mail operations."""
    def __init__(self,*,imap_cls=None,smtp_cls=None,tls_factory=None):
        self.imap_cls=imap_cls if imap_cls is not None else imaplib.IMAP4_SSL
        self.smtp_cls=smtp_cls if smtp_cls is not None else smtplib.SMTP_SSL
        self.tls_factory=(tls_factory if tls_factory is not None
                          else ssl.create_default_context)

    def probe(self,spec,secret):
        validate_spec(spec)
        if not isinstance(secret,str) or not secret:
            raise CredentialAuthError("keychain_invalid")
        imap_ok=False
        smtp_ok=False
        failure=None
        imap=None
        try:
            imap=self.imap_cls(IMAP_HOST,993,ssl_context=self.tls_factory(),
                               timeout=TIMEOUT)
            imap.login(spec.sender,secret)
            status,_=imap.list()
            imap_ok=(status=="OK")
        except Exception:
            failure="imap_auth_or_connection_failed"
        finally:
            if imap is not None:
                try:imap.logout()
                except Exception:pass
        if imap_ok:
            smtp=None
            try:
                smtp=self.smtp_cls(SMTP_HOST,465,context=self.tls_factory(),
                                   timeout=TIMEOUT)
                smtp.login(spec.sender,secret)
                code,_=smtp.noop()
                smtp_ok=(code==250)
            except Exception:
                failure="smtp_auth_or_connection_failed"
            finally:
                if smtp is not None:
                    try:smtp.quit()
                    except Exception:
                        try:smtp.close()
                        except Exception:pass
        return {"ok":bool(imap_ok and smtp_ok),
                "account_id":spec.account_id,"slot":spec.slot,
                "imap_authenticated":bool(imap_ok),
                "smtp_authenticated":bool(smtp_ok),
                "failure_code":failure if failure else (
                    None if smtp_ok else "auth_readiness_failed"),
                "smtp_messages_sent":0,"messages_fetched":0,
                "outbound_enabled":False,"can_send":False}


def inspect_only(database,actor,account_id,root,*,reader,connections):
    """No automatic invocation: production runtimes are unprovisioned."""
    spec=owner_spec(database,actor,account_id,root)
    if RUNTIME._read_control(spec)!="provisioned_inactive":
        raise CredentialAuthError("mailbox_runtime_not_commissioned")
    secret=reader.read(spec)
    try:result=connections.probe(spec,secret)
    finally:del secret
    after=owner_spec(database,actor,account_id,root)
    if after!=spec or RUNTIME._read_control(spec)!="provisioned_inactive":
        raise CredentialAuthError("mailbox_changed_during_probe")
    return {**result,"credential_cached":False}
