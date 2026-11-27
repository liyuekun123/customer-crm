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


def reply_all_cc(conn,inbound: dict,to_addr: str) -> str | None:
    """Original To and CC minus primary respondent and sender-side addresses."""
    primary=(to_addr or "").strip().lower()
    seen={primary}
    peers=[]
    for key in ("to_json","cc_json"):
        for email in _header_addresses(inbound.get(key)):
            if email in seen:
                continue
            seen.add(email)
            local,domain=EC.split_addr(email)
            if not local or EC.is_placeholder_domain(domain):
                continue
            if EOS.is_internal_address(email):
                continue
            contacts=conn.execute(
                "SELECT is_do_not_send,verify_result FROM contacts WHERE lower(email)=?",
                (email,),
            ).fetchall()
            if any(c["is_do_not_send"] or c["verify_result"] in
                   {"退信","无MX","语法非法","封禁"} for c in contacts):
                continue
            bounce=conn.execute(
                "SELECT 1 FROM events WHERE lower(bounce_addr)=? LIMIT 1",(email,),
            ).fetchone()
            if bounce:
                continue
            peers.append(email)
            if len(peers)>MAX_REPLY_ALL_PEERS:
                raise ValueError("Reply-all headers exceed safe recipient limit; manual review required")
    return ", ".join(peers) or None
