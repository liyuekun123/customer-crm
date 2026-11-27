"""M6-65 physical MIME-equivalence rehearsal for a future isolated worker.

Pure, read-only proof against current CRM approvals + a private durable queue.
No SMTP client, credentials, send operation, production route or network.
On success it STILL returns can_send=False; this is not a dispatch grant.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from email.message import EmailMessage
from email.utils import getaddresses
from pathlib import Path

import multi_sales_mail_hub_handoff_m663 as HANDOFF
import multi_sales_mail_hub_runtime_m659 as RUNTIME


class PhysicalProofError(ValueError):
    pass


def fictional_message_id(spec:RUNTIME.RuntimeSpec,email_id:str,
                         digest:str)->str:
    if not spec.sender.endswith("@example.test"):
        raise PhysicalProofError("Only fictional Message-ID construction")
    token=hashlib.sha256(
        f"m665|{spec.slot}|{email_id}|{digest}".encode()).hexdigest()[:32]
    return f"<m665-{token}@example.test>"


def _addresses(value):
    if not value:
        return []
    parsed=getaddresses([value] if isinstance(value,str) else list(value))
    if any(not addr or not addr.count("@")==1 for _,addr in parsed):
        raise PhysicalProofError("Invalid or incomplete address")
    return [addr.casefold() for _,addr in parsed]


def _part_text(part,subtype):
    """Compare EmailMessage normalized bytes as outgoing builder would."""
    expected=EmailMessage()
    expected.set_content(subtype[1],subtype=subtype[0])
    return part.get_content()==expected.get_content()


def check_physical_message(crm_db:Path,queue_db:Path,
                           spec:RUNTIME.RuntimeSpec,
                           email_id:str,approved_hash:str,
                           message:EmailMessage,
                           envelope_from:str,envelope_to:list[str],
                           *,dispatch_ref=None)->dict:
    if (not isinstance(message,EmailMessage)
        or not isinstance(envelope_to,list)
        or not spec.sender.endswith("@example.test")):
        raise PhysicalProofError("Synthetic SMTP boundary only")
    if not isinstance(approved_hash,str) or len(approved_hash)!=64:
        raise PhysicalProofError("Frozen approval digest invalid")
    try:
        with sqlite3.connect(Path(crm_db).resolve().as_uri()+"?mode=ro",
                             uri=True,timeout=5) as crm:
            crm.row_factory=sqlite3.Row
            crm.execute("PRAGMA query_only=ON")
            row=HANDOFF._approved(crm,spec,email_id,approved_hash)
            # Final dispatch and advance scheduling have different clocks.
            # At the due time, re-check local business hours without falsely
            # rejecting a once-valid plan as "scheduled too close".
            HANDOFF._content_safety(
                crm,spec,row,
                action="dispatch" if dispatch_ref is not None else "schedule",
                ref=dispatch_ref)
            intent=crm.execute("""SELECT * FROM personal_email_handoff_intents
                WHERE email_id=?""",(email_id,)).fetchone()
            if not intent:
                raise PhysicalProofError("Original formal handoff absent")
            handoff=dict(intent)
            if (handoff["sales_owner_user_id"]!=spec.owner_user_id
                or handoff["mailbox_account_id"]!=spec.account_id
                or handoff["approved_content_hash"]!=approved_hash
                or handoff["send_at_beijing"]!=row.get("send_at_beijing")
                or handoff["state"] not in ("in_flight","accepted")
                or handoff.get("remote_msgid") and handoff["state"]=="in_flight"):
                raise PhysicalProofError("Formal handoff no longer eligible")
        with sqlite3.connect(Path(queue_db).resolve().as_uri()+"?mode=ro",
                             uri=True,timeout=5) as queue:
            queue.execute("PRAGMA query_only=ON")
            entries=queue.execute("""SELECT slot,email_id,account_id,
                 owner_user_id,sender,approved_hash,send_at_beijing,
                 state,revision FROM m664_offline_handoffs
                 WHERE slot=? AND email_id=?""",
                 (spec.slot,email_id)).fetchall()
            if len(entries)!=1:
                raise PhysicalProofError("Unique private durable job missing")
            job=entries[0]
            if (job[:7]!=(spec.slot,email_id,spec.account_id,
                          spec.owner_user_id,spec.sender,approved_hash,
                          row.get("send_at_beijing")) or job[7]!="queued"):
                raise PhysicalProofError("Private queue no longer queued")
    except (OSError,sqlite3.Error,HANDOFF.HandoffProofError) as exc:
        raise PhysicalProofError("Physical preflight evidence unavailable") from exc
    if (len(message.get_all("From",[]))!=1
        or len(message.get_all("To",[]))!=1
        or len(message.get_all("Subject",[]))!=1
        or len(message.get_all("Message-ID",[]))!=1
        or len(message.get_all("Cc",[]))>1
        or len(message.get_all("References",[]))>1
        or len(message.get_all("In-Reply-To",[]))>1):
        raise PhysicalProofError("Duplicate or missing MIME header")
    approved_headers={"from","to","cc","subject","message-id",
                      "in-reply-to","references","date",
                      "mime-version","content-type","content-transfer-encoding"}
    if any(key.lower() not in approved_headers for key in message.keys()):
        raise PhysicalProofError("MIME adds an unapproved outer header")
    actual_from=_addresses(str(message["From"]))
    actual_to=_addresses(str(message["To"]))
    actual_cc=_addresses(str(message.get("Cc") or ""))
    expected_to=_addresses(row.get("to_addr") or "")
    expected_cc=_addresses(row.get("cc") or "")
    if (not expected_to or actual_from!=[spec.sender]
        or envelope_from.casefold()!=spec.sender
        or actual_to!=expected_to or actual_cc!=expected_cc
        or _addresses(envelope_to)!=expected_to+expected_cc):
        raise PhysicalProofError("Physical recipient or sender changed")
    references=HANDOFF._json_list(row.get("references_json"))
    expected_mid=fictional_message_id(spec,email_id,approved_hash)
    if (str(message["Message-ID"]).strip()!=expected_mid
        or str(message["Subject"])!=(row.get("subject") or "")
        or str(message.get("In-Reply-To") or "")!=(row.get("in_reply_to") or "")
        or str(message.get("References") or "").strip()!=" ".join(references)):
        raise PhysicalProofError("MIME subject, Message-ID or threading changed")
    plain=[p for p in message.walk()
           if p.get_content_type()=="text/plain"
           and p.get_content_disposition()!="attachment"]
    html=[p for p in message.walk()
          if p.get_content_type()=="text/html"
          and p.get_content_disposition()!="attachment"]
    body=row.get("body_text") or ""
    html_body=row.get("body_html") or ""
    if (len(plain)!=1 or not _part_text(plain[0],("plain",body))
        or len(html)!=(1 if html_body else 0)
        or html_body and not _part_text(html[0],("html",html_body))):
        raise PhysicalProofError("MIME content differs from approved text")
    paths=HANDOFF._json_list(row.get("attachments_json"))
    parts=[p for p in message.walk()
           if p.get_content_disposition()=="attachment"]
    if len(parts)!=len(paths) or len(parts)>10:
        raise PhysicalProofError("MIME attachments differ from approval")
    for raw,part in zip(paths,parts):
        path=Path(raw)
        if (not path.is_file() or path.is_symlink()
            or part.get_filename()!=path.name
            or part.get_payload(decode=True)!=path.read_bytes()):
            raise PhysicalProofError("Attachment name or binary differs")
    if any((p.get_content_disposition()=="inline"
            or p.get_content_type()=="message/rfc822"
            or p.get_content_maintype()=="multipart" and
               p.get_content_subtype() not in ("mixed","alternative")
            or (not p.is_multipart()
                and p not in plain and p not in html and p not in parts))
           for p in message.walk()):
        raise PhysicalProofError("Additional unapproved MIME part")
    return {"ok":True,"email_id":email_id,"account_id":spec.account_id,
            "runtime_slot":spec.slot,"smtp_messages_sent":0,
            "real_network_used":False,"can_send":False,
            "physical_mime_equal":True,"durable_revision":job[8]}
