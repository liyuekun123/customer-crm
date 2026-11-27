"""Read-only RFC thread provenance for SAME-RECIPIENT outbound follow-ups.

An outbound follow-up legitimately replies to a previously SENT introduction,
not to an inbound buyer email. The parent must be a unique archived, accepted
SMTP job for the same recipient/contact/customer and SAME personal sender.
Legacy Alex 4192 parents may be unbound only for Alex's new verified 4193
account. Thread headers and quoted content must remain byte-consistent.
This grants NO approval, scheduling, or sending authorization on its own.
"""
from __future__ import annotations

import json
import re
import sqlite3

_MID = re.compile(r"^<[A-Za-z0-9._%+@-]{3,250}>$")
_QUOTE_TEXT = "------------------ Original Message ------------------"


def _conversation_subject(value: str) -> str:
    """Thread subjects must stay in the same conversation, not stack Re:."""
    return re.sub(r"^(?:re\s*:\s*)+", "", str(value or "").strip(),
                  flags=re.I).strip().casefold()


def verified_current_alex_account(
    conn: sqlite3.Connection, owner_user_id: str, mailbox_account_id: str
) -> bool:
    """Confirm the REAL mailbox address, not a numeric 4192/4193 internal ID."""
    if owner_user_id!="usr_alex" or not mailbox_account_id:
        return False
    account=conn.execute(
        """SELECT address_normalized,company_id,channel,
                  verification_status,enabled
           FROM channel_accounts WHERE id=?""",(mailbox_account_id,)
    ).fetchone()
    return bool(account
        and str(account["address_normalized"] or "").strip().casefold()
            =="alex@lanjingchemical.com"
        and account["company_id"]=="LANJING" and account["channel"]=="email"
        and account["verification_status"]=="verified" and account["enabled"])


def verified_legacy_alex_source(
    conn: sqlite3.Connection, source: dict, *,
    customer_id: str, contact_id: str, to_addr: str,
    owner_user_id: str, mailbox_account_id: str,
) -> bool:
    """A 4192 Alex SMTP success can parent a 4193 Alex reply.

    4192 did not persist mailbox_account_id, but that must NOT destroy
    continuity with Alex's same real email address. Require the historical
    durable SMTP+Sent proof and exact customer, contact, recipient, and sender
    evidence. This never enables an Iris or other employee parent.
    """
    mid=str(source.get("smtp_message_id") or "").strip()
    if not (verified_current_alex_account(
                conn,owner_user_id,mailbox_account_id)
            and source.get("mailbox_account_id") is None
            and source.get("sales_owner_user_id") in (None,"usr_alex")
            and source.get("customer_id")==customer_id
            and source.get("contact_id")==contact_id
            and contact_id
            and str(source.get("to_addr") or "").strip().casefold()==
                str(to_addr or "").strip().casefold()
            and to_addr
            and source.get("status") in ("sent","sent_archive_failed")
            and source.get("smtp_status") in ("sent","accepted")
            and source.get("delivery_status")=="smtp_accepted_all"
            and source.get("archive_status")=="archived"
            and source.get("sent_at") and source.get("email_mcp_msgid")
            and _MID.fullmatch(mid)
            and mid.lower().endswith("@lanjingchemical.com>")):
        return False
    # The Message-ID must be unique across the whole outbox, not merely
    # within one customer.
    rows=conn.execute("SELECT id FROM email_outbox WHERE smtp_message_id=?",
                      (mid,)).fetchall()
    return len(rows)==1 and rows[0]["id"]==source.get("id")


def exact_parent(conn:sqlite3.Connection, row:dict)->dict|None:
    mid=str(row.get("in_reply_to") or "")
    if (not _MID.fullmatch(mid) or row.get("reply_to_inbound_id")
            or not row.get("customer_id") or not row.get("mailbox_account_id")
            or not row.get("sales_owner_user_id")
            or row.get("sent_at") or row.get("smtp_message_id")):
        return None
    try:
        refs=json.loads(row.get("references_json") or "[]")
    except (TypeError,ValueError):
        return None
    if not isinstance(refs,list) or not refs:
        return None
    parents=conn.execute("""SELECT * FROM email_outbox
          WHERE smtp_message_id=? AND customer_id=?""",
          (mid,row["customer_id"])).fetchall()
    if len(parents)!=1:
        return None
    p=dict(parents[0])
    if (p["id"]==row.get("id") or
            p.get("status") not in ("sent","sent_archive_failed") or
            p.get("smtp_status") not in ("sent","accepted") or
            p.get("delivery_status") not in ("smtp_accepted_all",) or
            p.get("archive_status")!="archived" or
            not p.get("sent_at") or not p.get("email_mcp_msgid") or
            p.get("to_addr","").strip().casefold() !=
                str(row.get("to_addr") or "").strip().casefold() or
            not row.get("to_addr") or
            p.get("contact_id") != row.get("contact_id") or
            not p.get("contact_id") or
            not str(row.get("subject") or "").lower().startswith("re:") or
            not _conversation_subject(p.get("subject")) or
            _conversation_subject(p.get("subject")) !=
                _conversation_subject(row.get("subject")) or
            (bool(row.get("created_at")) and
                p["sent_at"] > row["created_at"])):
        return None
    # Formal 4193-to-4193 follow-ups are always pinned to the same account.
    # Legacy Alex was sent while 4192 had no frozen personal mailbox fields.
    if p.get("mailbox_account_id") is None:
        if not verified_legacy_alex_source(
                conn,p,customer_id=row["customer_id"],
                contact_id=row.get("contact_id"),to_addr=row.get("to_addr"),
                owner_user_id=row["sales_owner_user_id"],
                mailbox_account_id=row["mailbox_account_id"]):
            return None
    elif (p["mailbox_account_id"] != row["mailbox_account_id"]
          or p.get("sales_owner_user_id")!=row["sales_owner_user_id"]):
        return None
    try:
        history=json.loads(p.get("references_json") or "[]")
    except (TypeError,ValueError):
        return None
    if (not isinstance(history,list) or
            refs!=[*(str(x) for x in history),mid]):
        return None
    # Legacy reply renderer embeds the actual prior mail, not merely an
    # arbitrary Message-ID. A truncated or mismatched quote fails closed.
    body=str(row.get("body_text") or "")
    html=str(row.get("body_html") or "")
    if _QUOTE_TEXT not in body or "<blockquote" not in html.lower():
        return None
    quote=body.split(_QUOTE_TEXT,1)[1]
    if (str(p.get("subject") or "") not in quote
        or str(p["to_addr"]).casefold() not in quote.casefold()):
        return None
    # A substantial exact line of the formerly SENT source mail must
    # be present in the quoted section to prevent invented parent links.
    evidence=[s.strip() for s in (p.get("body_text") or "").splitlines()
              if len(s.strip())>=35]
    if not evidence or not any(line in quote for line in evidence):
        return None
    return p
