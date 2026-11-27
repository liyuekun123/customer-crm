"""M6-75 interactive AUTH-only validation of an EXISTING independent item.

Never call this from an engineering agent or scheduler. The human operator
must explicitly invoke it from their own Mac Terminal after enrollment.
Reads the separate Keychain credential in memory only for verified IMAP
login/LIST and SMTP login/NOOP. Never FETCH/APPEND/SEND/MAIL/RCPT/DATA.
No CRM or queue writes and no release of message sending gates.
"""
from __future__ import annotations

import argparse
import json
import sys

import m674_iris_credential_metadata_readonly as READY
import multi_sales_mail_hub_auth_readiness_m674 as IDENTITY
import multi_sales_mail_hub_credential_m662 as AUTH


class AuthOnlyRefused(ValueError):
    pass


def check_only(*,tty_check=None,confirm=None,metadata_reader=None,
               secret_reader=None,connections=None):
    tty_check=tty_check if tty_check is not None else (
        lambda:sys.stdin.isatty() and sys.stderr.isatty())
    confirm=confirm if confirm is not None else input
    if not tty_check():
        raise AuthOnlyRefused("Authentication requires a human Mac Terminal")
    db,actor,account,spec,_=READY.preflight()
    if spec.sender!="iris@lanjingchemical.com":
        raise AuthOnlyRefused("Only the separately configured Iris scope")
    metadata_reader=(metadata_reader if metadata_reader is not None
                     else IDENTITY.KeychainMetadataReader())
    metadata=IDENTITY.inspect_metadata(db,actor,account,READY.ROOT/"runtime",
                                       reader=metadata_reader)
    if not metadata["keychain_item_exists"]:
        raise AuthOnlyRefused("Separate Keychain item is not configured")
    if confirm("Verify IMAP/SMTP AUTH only, without sending? Type AUTH: ")!="AUTH":
        raise AuthOnlyRefused("Operator has not requested authentication")
    secret_reader=(secret_reader if secret_reader is not None
                   else AUTH.KeychainReader())
    connections=(connections if connections is not None
                 else AUTH.AuthOnlyConnections())
    # This existing M6-62 adapter calls KeychainReader.read (transient memory)
    # and TLS-authenticates IMAP LIST and SMTP NOOP, without fetching mail.
    result=AUTH.inspect_only(db,actor,account,READY.ROOT/"runtime",
                              reader=secret_reader,connections=connections)
    current=IDENTITY.prepared_spec(db,actor,account,READY.ROOT/"runtime")
    if current!=spec or result.get("outbound_enabled") is not False or (
            result.get("can_send") is not False or
            result.get("smtp_messages_sent")!=0 or
            result.get("messages_fetched")!=0):
        raise AuthOnlyRefused("Authentication evidence or account changed")
    return {"ok":bool(result["ok"]),
            "mailbox_id":spec.sender,
            "imap_authenticated":result["imap_authenticated"],
            "smtp_authenticated":result["smtp_authenticated"],
            "failure_code":result["failure_code"],
            "credential_cached":False,
            "smtp_messages_sent":0,"messages_fetched":0,
            "outbound_enabled":False,"can_send":False}


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--authenticate-only",required=True,
                        action="store_true")
    parser.parse_args()
    try:
        result=check_only()
        print(json.dumps(result,ensure_ascii=False,sort_keys=True))
        return 0 if result["ok"] else 1
    except (AuthOnlyRefused,READY.InspectionBlocked,
            IDENTITY.CredentialReadinessError,
            AUTH.CredentialAuthError,ValueError,OSError):
        print(json.dumps({"ok":False,
            "reason":"auth_only_probe_not_completed",
            "password_logged":False,
            "smtp_messages_sent":0,"messages_fetched":0,
            "can_send":False},sort_keys=True))
        return 1


if __name__=="__main__":
    sys.exit(main())
