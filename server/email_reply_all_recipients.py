"""Deterministic Reply-all recipients from the original inbound email headers.

Never infer CC from message body, AI output or CRM contact guesses.
Exclude our own addresses, the primary sender, duplicate/invalid/opt-out/
known-bounced mailboxes. Existing user approval is still required.
"""
from __future__ import annotations

import json
from email.utils import getaddresses
from typing import Any

import emailcheck as EC
import email_outbox_service as EOS

MAX_REPLY_ALL_PEERS = 20


def _header_addresses(raw: Any) -> list[str]:
    if not raw:
        return []
    try:
        arr=json.loads(raw) if isinstance(raw,str) else raw
    except (ValueError,TypeError):
        return []
    if not isinstance(arr,list):
        return []
    tokens=[]
    for value in arr:
        if isinstance(value,str):
            tokens.append(value)
        elif isinstance(value,dict):
            # Some mail providers serialize address objects instead of strings.
            tokens.append(str(value.get("email") or value.get("address") or ""))
    return [addr.strip().lower() for _,addr in getaddresses(tokens) if addr.strip()]


def parse_address_list(raw: Any) -> list[str]:
    """Parse a comma-separated header string or JSON list into normalized lowercase emails."""
    if not raw:
        return []
    if isinstance(raw, (list, tuple)):
        return _header_addresses(raw)
    text = str(raw).strip()
    if not text:
        return []
    if text.startswith("["):
        parsed = _header_addresses(text)
        if parsed:
            return parsed
    out: list[str] = []
    seen: set[str] = set()
    for _, addr in getaddresses([text]):
        norm = (addr or "").strip().lower()
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _is_eligible_reply_peer(conn, email: str, *, self_email: str | None = None) -> bool:
    norm = (email or "").strip().lower()
    if not norm or "@" not in norm:
        return False
    if self_email and norm == self_email.strip().lower():
        return False
    local, domain = EC.split_addr(norm)
    if not local or EC.is_placeholder_domain(domain):
        return False
    if EOS.is_internal_address(norm):
        return False
    if conn is not None:
        contacts = conn.execute(
            "SELECT is_do_not_send,verify_result FROM contacts WHERE lower(email)=?",
            (norm,),
        ).fetchall()
        if any(
            c["is_do_not_send"]
            or c["verify_result"] in {"退信", "无MX", "语法非法", "封禁"}
            for c in contacts
        ):
            return False
        bounce = conn.execute(
            "SELECT 1 FROM events WHERE lower(bounce_addr)=? LIMIT 1",
            (norm,),
        ).fetchone()
        if bounce:
            return False
    return True


def reply_all_recipients(
    conn,
    inbound: dict,
    *,
    self_email: str | None = None,
) -> tuple[str, str | None]:
    """Standard RFC 5322 Reply-All recipients (matches Mailbird / Outlook / Gmail).

    - To: original From (primary sender) + other eligible addresses in original To.
    - Cc: eligible addresses in original Cc not already present in To.
    Excludes our own/internal addresses, duplicates, invalid, DNC, and bounced mailboxes.
    """
    primary_list = parse_address_list(inbound.get("from_addr") or "")
    if not primary_list:
        return "", None
    primary = primary_list[0]

    to_list: list[str] = [primary]
    seen: set[str] = {primary}
    for email in _header_addresses(inbound.get("to_json")):
        if email in seen:
            continue
        if not _is_eligible_reply_peer(conn, email, self_email=self_email):
            continue
        seen.add(email)
        to_list.append(email)
        if len(to_list) > MAX_REPLY_ALL_PEERS:
            raise ValueError("Reply-all To headers exceed safe recipient limit; manual review required")

    cc_list: list[str] = []
    for email in _header_addresses(inbound.get("cc_json")):
        if email in seen:
            continue
        if not _is_eligible_reply_peer(conn, email, self_email=self_email):
            continue
        seen.add(email)
        cc_list.append(email)
        if len(to_list) + len(cc_list) > MAX_REPLY_ALL_PEERS + 1:
            raise ValueError("Reply-all headers exceed safe recipient limit; manual review required")

    return ", ".join(to_list), (", ".join(cc_list) or None)


def reply_to_addresses_match_parent(
    parent_inbound: dict,
    to_addr: str | None,
    *,
    self_email: str | None = None,
) -> bool:
    """Validate that a reply draft's To header strictly follows RFC 5322 Reply / Reply-All.

    - Must contain at least one valid address and include parent_inbound['from_addr'].
    - Any additional To address beyond parent from_addr MUST have appeared in the parent
      inbound email's original To or Cc headers (never an arbitrary stranger) and must not
      be the employee's own sender address.
    """
    parent_from_list = parse_address_list(parent_inbound.get("from_addr") or "")
    to_addrs = parse_address_list(to_addr or "")
    if not parent_from_list or not to_addrs:
        return False
    parent_from = parent_from_list[0]
    if parent_from not in to_addrs:
        return False
    if len(to_addrs) == 1:
        return to_addrs[0] == parent_from
    if len(to_addrs) > MAX_REPLY_ALL_PEERS:
        return False
    allowed_peers = set(_header_addresses(parent_inbound.get("to_json"))) | set(
        _header_addresses(parent_inbound.get("cc_json"))
    )
    self_norm = (self_email or "").strip().lower()
    for addr in to_addrs:
        if addr == parent_from:
            continue
        if self_norm and addr == self_norm:
            return False
        if EOS.is_internal_address(addr):
            return False
        if addr not in allowed_peers:
            return False
        local, domain = EC.split_addr(addr)
        if not local or EC.is_placeholder_domain(domain):
            return False
    return True


def contact_matches_to_addr(
    contact_email: str | None,
    to_addr: str | None,
    *,
    is_reply: bool = False,
) -> bool:
    """Match contact email against draft to_addr (single exact match, or member for Reply-All)."""
    c_norm = (contact_email or "").strip().lower()
    if not c_norm:
        return False
    if not is_reply:
        return c_norm == (to_addr or "").strip().lower()
    return c_norm in parse_address_list(to_addr or "")


def reply_all_cc(conn, inbound: dict, to_addr: str) -> str | None:
    """Original To and CC minus all To recipients and sender-side addresses."""
    seen = set(parse_address_list(to_addr))
    peers: list[str] = []
    for key in ("to_json", "cc_json"):
        for email in _header_addresses(inbound.get(key)):
            if email in seen:
                continue
            seen.add(email)
            if not _is_eligible_reply_peer(conn, email):
                continue
            peers.append(email)
            if len(peers) > MAX_REPLY_ALL_PEERS:
                raise ValueError("Reply-all headers exceed safe recipient limit; manual review required")
    return ", ".join(peers) or None
