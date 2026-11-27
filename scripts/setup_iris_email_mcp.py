"""One-time owner-run Iris Hostinger email connection; never prints a secret.

Run on the Mac terminal. The real mailbox password/app-password is requested
locally with getpass, tested with IMAP LIST and SMTP NOOP (NO outbound mail),
then stored in macOS Login Keychain. No CRM customer, task or outbox mutation.
"""
from __future__ import annotations

import getpass
import imaplib
import json
import smtplib
import subprocess
import sys

EMAIL="iris@lanjingchemical.com"
KEYCHAIN="com.lanjing.crm.email.iris"


def verify(email,password,*,imap_cls=imaplib.IMAP4_SSL,smtp_cls=smtplib.SMTP_SSL):
    result={"ok":False,"imap_authenticated":False,"smtp_authenticated":False,
            "mail_sent":False,"crm_changed":False,"email":email}
    imap=None
    try:
        imap=imap_cls("imap.hostinger.com",993,timeout=12)
        imap.login(email,password)
        state,_=imap.list()
        if state!="OK":raise RuntimeError("imap_list_failed")
        result["imap_authenticated"]=True
    except Exception as exc:
        result["imap_error_type"]=type(exc).__name__
    finally:
        if imap:
            try:imap.logout()
            except Exception:pass
    smtp=None
    try:
        smtp=smtp_cls("smtp.hostinger.com",465,timeout=12)
        smtp.login(email,password)
        state,_=smtp.noop()
        if state!=250:raise RuntimeError("smtp_noop_failed")
        result["smtp_authenticated"]=True
    except Exception as exc:
        result["smtp_error_type"]=type(exc).__name__
    finally:
        if smtp:
            try:smtp.quit()
            except Exception:
                try:smtp.close()
                except Exception:pass
    result["ok"]=result["imap_authenticated"] and result["smtp_authenticated"]
    return result


def main():
    if sys.platform!="darwin":raise SystemExit("Run this script on the CRM Mac")
    print("Connect current CRM employee mailbox:",EMAIL)
    print("Use this mailbox's Hostinger password or app password; not your CRM login password.")
    password=getpass.getpass("Mailbox password (hidden): ")
    if not password:raise SystemExit("No password entered; unchanged")
    outcome=verify(EMAIL,password)
    print(json.dumps(outcome,ensure_ascii=False))
    if not outcome["ok"]:
        raise SystemExit("IMAP/SMTP not both authenticated; no credential saved")
    # `security` accepts a value on the command-line; keep child lifetime
    # short, never run with shell=True, no logs, stdout/stderr redacted.
    # Future migration can use native SecKeychainItemCreate APIs.
    try:
        stored=subprocess.run(["/usr/bin/security","add-generic-password",
            "-U","-s",KEYCHAIN,"-a",EMAIL,"-w",password],
            capture_output=True,timeout=12,check=False)
    finally:password=None
    if stored.returncode:
        raise SystemExit("Keychain refused credential; no CRM settings changed")
    print("Iris mailbox credential stored in macOS Keychain.")
    print("The Iris email bridge can now be started; CRM sending remains disabled until verified account authorization.")


if __name__=="__main__":main()
