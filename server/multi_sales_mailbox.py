"""M3 account-bound Lanjing email transport and signature resolver.

This is a *new* opt-in adapter. Existing Alex Email MCP keeps its own bridge
while M3/M6 is being verified; never route an unknown employee via Alex.
Tests inject HTTP MockTransport and use a temporary SQLite database.
"""
from __future__ import annotations

import hashlib
import httpx
import json
import os
import sqlite3
from urllib.parse import urlparse


class MailboxIdentityError(RuntimeError):
    pass


def _account_row(conn: sqlite3.Connection, owner_user_id: str, account_id: str | None, *, allow_inactive: bool = False):
    row = conn.execute(
        """SELECT c.*, b.permission, b.active binding_active, u.status user_status,
                  p.transport_key endpoint, p.status transport_status
           FROM channel_accounts c
           JOIN user_channel_bindings b ON b.account_id=c.id AND b.user_id=?
           JOIN crm_users u ON u.id=b.user_id
           LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
           WHERE c.id=COALESCE(?,(SELECT default_email_account_id
                                  FROM crm_user_preferences WHERE user_id=?))
             AND c.company_id='LANJING' AND c.channel='email'""",
        (owner_user_id, account_id, owner_user_id),
    ).fetchone()
    if not row:
        raise MailboxIdentityError("Sales user has no binding to this email account")
    data = dict(row)
    if not allow_inactive and (data["user_status"] != "active" or not data["binding_active"]):
        raise MailboxIdentityError("Sales user or email binding is disabled")
    return data


def bound_mailbox(conn: sqlite3.Connection, owner_user_id: str,
                  account_id: str | None = None, *, for_send: bool = False,
                  for_reconcile: bool = False):
    data = _account_row(conn, owner_user_id, account_id, allow_inactive=for_reconcile)
    if for_send:
        if not data["enabled"] or data["verification_status"] != "verified":
            raise MailboxIdentityError("Email account identity not verified for outbound")
        if data["transport_status"] != "ready":
            raise MailboxIdentityError("Email MCP profile is not ready")
    return data


def bound_employee_identity_mailbox(conn: sqlite3.Connection, owner_user_id: str,
                                    account_id: str) -> dict:
    """Resolve the authenticated sales employee's own corporate mailbox.

    A mailbox owner binding is necessary but not sufficient: the immutable
    sender identity must match this user's company login, not a colleague's
    account or a legacy/global transport. Read-only lookup, never enables send.
    """
    mailbox=bound_mailbox(conn,owner_user_id,account_id,for_send=False)
    user=conn.execute(
        "SELECT username,role,status FROM crm_users WHERE id=?",
        (owner_user_id,)).fetchone()
    if (not user or user[2]!="active" or mailbox["permission"]!="owner"
            or not mailbox["binding_active"]):
        raise MailboxIdentityError("Mailbox does not match employee's own corporate identity")
    if (user[1]=="sales" and str(user[0] or "").strip().lower()==
            str(mailbox["address_normalized"] or "").strip().lower()):
        return mailbox
    # Admin Alex logs in with the alexli alias. Only the unified 4193
    # transport may use his independently proven, unique mailbox owner.
    if user[1]=="admin" and mailbox.get("endpoint")=="http://127.0.0.1:4193":
        try:
            import multi_sales_mail_hub_m658 as HUB
            owned=HUB._mailbox(conn,owner_user_id,account_id)
            if (owned["email"]==mailbox["address_normalized"]
                    and owned["transport_key"]=="http://127.0.0.1:4193"):
                return mailbox
        except (HUB.MailHubRegistryError,HUB.MailHubAuthError,KeyError):
            pass
    raise MailboxIdentityError("Mailbox does not match employee's own corporate identity")


def signature_snapshot(conn: sqlite3.Connection, account_id: str) -> dict:
    row = conn.execute(
        "SELECT * FROM email_account_signatures WHERE account_id=?", (account_id,),
    ).fetchone()
    if not row:
        raise MailboxIdentityError("This mailbox has no individual email signature")
    data = dict(row)
    payload = {
        "signature_text": data["signature_text"],
        "signature_html": data["signature_html"],
        "version": data["version"],
        "show_logo": data["show_logo"],
    }
    digest = hashlib.sha256(json.dumps(payload,sort_keys=True,ensure_ascii=False).encode("utf-8")).hexdigest()
    return {**payload, "snapshot_hash": digest}


def sender_snapshot_hash(mailbox: dict) -> str:
    identity = f"LANJING|{mailbox['id']}|{mailbox['address_normalized']}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def validate_outbox_account(conn: sqlite3.Connection, row: dict) -> dict:
    """Owner -> frozen mailbox -> signature gate. Never switch sender at dispatch."""
    cust = conn.execute("SELECT owner_user_id FROM customers WHERE id=?",
                        (row.get("customer_id"),)).fetchone()
    if not cust or not cust[0]:
        raise MailboxIdentityError("Customer has no verified owner")
    owner = cust[0]
    if row.get("sales_owner_user_id") != owner:
        raise MailboxIdentityError("Outbox owner differs from customer owner")
    account_id = str(row.get("mailbox_account_id") or "")
    if not account_id:
        raise MailboxIdentityError("Outbox missing immutable sender account")
    mailbox = bound_mailbox(conn, owner, account_id, for_send=True)
    signature = signature_snapshot(conn, account_id)
    if row.get("signature_snapshot_hash") != signature["snapshot_hash"]:
        raise MailboxIdentityError("Email signature changed; new human approval required")
    if row.get("sender_identity_hash") != sender_snapshot_hash(mailbox):
        raise MailboxIdentityError("Sender identity snapshot does not match verified mailbox")
    return mailbox


def _endpoint(value: str, allowed_ports: set[int]) -> str:
    parsed = urlparse(str(value or ""))
    if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
            or parsed.port not in allowed_ports or parsed.username or parsed.password
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
        raise MailboxIdentityError("Email MCP target must be an explicitly allowed loopback endpoint")
    if parsed.port == 4191:
        raise MailboxIdentityError("Retired Luoke email service is forbidden")
    return f"http://127.0.0.1:{parsed.port}"


def allowed_ports_from_env() -> set[int]:
    raw = os.environ.get("CRM_EMAIL_MCP_ALLOWED_PORTS", "4192")
    result = set()
    for s in raw.split(","):
        try:
            port = int(s.strip())
        except ValueError as exc:
            raise MailboxIdentityError("Invalid CRM_EMAIL_MCP_ALLOWED_PORTS") from exc
        if not 4192 <= port <= 65535:
            raise MailboxIdentityError("Unapproved Email MCP port")
        result.add(port)
    return result


class EmailAccountTransport:
    def __init__(self, *, transport: httpx.BaseTransport | None = None,
                 allowed_ports: set[int] | None = None):
        self.transport = transport
        self.allowed_ports = allowed_ports if allowed_ports is not None else allowed_ports_from_env()

    def request(self, conn: sqlite3.Connection, owner_user_id: str, account_id: str,
                method: str, path: str, payload: dict | None = None,
                *, allow_statuses: set[str] | None = None) -> dict:
        # Job lookup, cancellation, and IMAP reads MUST remain available when
        # outbound sending is paused. Otherwise unknown delivery cannot safely
        # be reconciled and cancelled in the original sender's queue.
        outbound = path in {"/email/send", "/email/schedule"}
        # Reconciliation and cancel are non-dispatch operations, including after
        # employee suspension; queue identity is still checked at the bridge.
        if not ((method.upper() == "GET" and path.startswith("/email/jobs/"))
                or (method.upper() == "POST" and path in {"/email/send", "/email/schedule", "/email/cancel"})
                or path.startswith("/imap/")):
            raise MailboxIdentityError("Unsupported account-scoped mailbox API")
        mailbox = bound_mailbox(conn, owner_user_id, account_id,
                                for_send=outbound, for_reconcile=not outbound)
        endpoint = _endpoint(mailbox.get("endpoint"), self.allowed_ports)
        request_payload = dict(payload or {})
        if outbound:
            if request_payload.get("expected_sender") not in {None, mailbox["address_normalized"]}:
                raise MailboxIdentityError("Draft sender does not match mailbox identity")
            request_payload["expected_sender"] = mailbox["address_normalized"]
            if not str(request_payload.get("external_id") or "").strip():
                raise MailboxIdentityError("Account-scoped dispatch requires idempotent external_id")
        try:
            with httpx.Client(timeout=25,transport=self.transport,trust_env=False) as http:
                probe = http.get(endpoint + "/health")
                identity = probe.json()
                if (probe.status_code >= 400 or not identity.get("ok")
                        or identity.get("company_id") != "LANJING"
                        or str(identity.get("mailbox_id") or "").lower() != mailbox["address_normalized"]
                        or (outbound and identity.get("read_only"))):
                    raise MailboxIdentityError("MCP bridge real sender identity mismatch or read-only")
                response = http.request(method.upper(), endpoint + path,
                                        json=request_payload if payload is not None else None)
                result = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise MailboxIdentityError("Email MCP request unavailable or non-JSON") from exc
        if (response.status_code >= 400 or not result.get("ok")) and result.get("status") not in (allow_statuses or set()):
            raise MailboxIdentityError("Email MCP rejected account-scoped request")
        return result
