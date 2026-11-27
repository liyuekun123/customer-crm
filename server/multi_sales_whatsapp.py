"""M4 multi-account WhatsApp bridge adapter (inactive until full worker integration).

Each sender has its own local Bridge, browser profile, queue and token reference.
Never use the legacy shared WA_SCHEDULER_TOKEN or infer from the recipient number.
"""
from __future__ import annotations

import hashlib
import httpx
import os
import sqlite3
import subprocess
from urllib.parse import urlparse


class WhatsAppIdentityError(RuntimeError):
    pass


def _phone(value) -> str:
    raw = "".join(c for c in str(value or "") if c.isdigit())
    if len(raw) < 8 or len(raw) > 15:
        raise WhatsAppIdentityError("Invalid sender WhatsApp E.164 identity")
    return "+" + raw


def bound_whatsapp(conn: sqlite3.Connection, user_id: str, account_id: str | None = None,
                   *, operational: bool = False) -> dict:
    row = conn.execute(
        """SELECT c.*,u.status user_status,b.active binding_active,
                  p.bridge_id endpoint,p.queue_namespace,p.credential_ref,
                  p.status transport_status
           FROM channel_accounts c JOIN user_channel_bindings b ON b.account_id=c.id
           JOIN crm_users u ON u.id=b.user_id
           LEFT JOIN whatsapp_transport_profiles p ON p.wa_account_id=c.id
           WHERE b.user_id=? AND c.id=COALESCE(
              ?, (SELECT default_wa_account_id FROM crm_user_preferences WHERE user_id=?))
             AND c.company_id='LANJING' AND c.channel='whatsapp'""",
        (user_id, account_id, user_id),
    ).fetchone()
    if not row:
        raise WhatsAppIdentityError("No assigned WhatsApp account for sales employee")
    result = dict(row)
    if result["user_status"] != "active" or not result["binding_active"]:
        raise WhatsAppIdentityError("Employee or WhatsApp binding inactive")
    if operational and (not result["enabled"] or result["verification_status"] != "verified"
                        or result["transport_status"] != "ready"):
        raise WhatsAppIdentityError("WhatsApp sending identity has not been verified")
    return result


def sender_identity_hash(account: dict) -> str:
    value = f"LANJING|{account['id']}|{_phone(account['address_normalized'])}"
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def validate_outbox_sender(conn: sqlite3.Connection, row: dict) -> dict:
    customer = conn.execute("SELECT owner_user_id FROM customers WHERE id=?",
                            (row.get("customer_id"),)).fetchone()
    if not customer or not customer[0] or customer[0] != row.get("sales_owner_user_id"):
        raise WhatsAppIdentityError("WA task owner differs from customer's assigned owner")
    account_id = row.get("wa_account_id")
    if not account_id:
        raise WhatsAppIdentityError("Outbox has no WhatsApp sending account")
    account = bound_whatsapp(conn, customer[0], account_id, operational=True)
    if row.get("sender_identity_hash") != sender_identity_hash(account):
        raise WhatsAppIdentityError("WA sender snapshot mismatch; reapprove")
    return account


def _endpoint(raw, allowed_ports: set[int]) -> str:
    url = urlparse(str(raw or ""))
    if (url.scheme != "http" or url.hostname not in {"127.0.0.1","localhost","::1"}
            or url.port not in allowed_ports or url.port == 41739
            or url.username or url.password or url.path not in {"","/"}
            or url.query or url.fragment):
        raise WhatsAppIdentityError("WA Bridge is not on an explicitly allowed loopback endpoint")
    return f"http://127.0.0.1:{url.port}"


def allowed_ports_from_env() -> set[int]:
    raw = os.environ.get("CRM_WA_ALLOWED_PORTS", "41740")
    ports = set()
    for s in raw.split(","):
        try:
            port = int(s.strip())
        except ValueError as exc:
            raise WhatsAppIdentityError("WA bridge allowlist invalid") from exc
        if port <= 41739 or port > 65535:
            raise WhatsAppIdentityError("Retired or forbidden WA bridge port")
        ports.add(port)
    return ports


def _keychain_token(account: dict) -> str:
    service = "com.lanjing.crm.wa.bridge"
    key = str(account.get("credential_ref") or account["id"])
    try:
        p = subprocess.run(
            ["/usr/bin/security","find-generic-password","-s",service,"-a",key,"-w"],
            check=False, capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise WhatsAppIdentityError("WA credential unavailable") from exc
    if p.returncode or not p.stdout.strip():
        raise WhatsAppIdentityError("WA credential unavailable")
    return p.stdout.rstrip("\r\n")


class WhatsAppAccountTransport:
    def __init__(self, *, transport: httpx.BaseTransport | None = None,
                 allowed_ports: set[int] | None = None, token_resolver=None):
        self.transport = transport
        self.allowed_ports = allowed_ports if allowed_ports is not None else allowed_ports_from_env()
        self.token_resolver = token_resolver or _keychain_token

    def request(self, conn: sqlite3.Connection, user_id: str, account_id: str,
                method: str, path: str, body: dict | None = None) -> dict:
        account = bound_whatsapp(conn,user_id,account_id,operational=True)
        endpoint = _endpoint(account.get("endpoint"),self.allowed_ports)
        if not account.get("queue_namespace"):
            raise WhatsAppIdentityError("Missing WA bridge account queue namespace")
        if not path.startswith(("/v1/tasks","/v1/history/")):
            raise WhatsAppIdentityError("Unsupported WA account bridge path")
        try:
            with httpx.Client(timeout=15,transport=self.transport,trust_env=False) as http:
                response = http.get(endpoint + "/health")
                identity = response.json()
                if (response.status_code >= 400 or not identity.get("ok")
                        or identity.get("company_id") != "LANJING"
                        or identity.get("queue_id") != account["queue_namespace"]
                        or _phone(identity.get("account_phone")) != _phone(account["address_normalized"])):
                    raise WhatsAppIdentityError("WA bridge logged-in sender/queue identity mismatch")
                token = self.token_resolver(account)
                if not token:
                    raise WhatsAppIdentityError("WA bridge account token missing")
                result = http.request(method.upper(),endpoint + path,
                                      json=body if body is not None else None,
                                      headers={"Authorization":f"Bearer {token}"} )
                data = result.json()
        except (httpx.HTTPError,ValueError) as exc:
            raise WhatsAppIdentityError("WA bridge unavailable or invalid response") from exc
        if result.status_code >= 400 or not data.get("ok"):
            raise WhatsAppIdentityError("WA bridge rejected account-scoped operation")
        return data


def scoped_history_hash(sender_account_id: str, customer_phone: str, message_key: str) -> str:
    """New multi-WA receipts must not collide with old legacy source_hash."""
    text = f"wa_history_bridge_v2|{sender_account_id}|{_phone(customer_phone)}|{message_key}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
