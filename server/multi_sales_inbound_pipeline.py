"""M6-04 deterministic multi-mailbox inbound application (not scheduled yet).

Only exact, immutable outbound Message-ID + original sender account + current
customer-owner evidence allows automated reply/bounce business effects. Unknown,
forwarded, conflicting and brand-new inquiries go to the *receiving account's*
review queue, never to Alex. The legacy inbound global matcher is only invoked
after all three identity gates pass; each UID is then checkpointed atomically.
No SMTP operation, AI generation, customer search or external sends here.
"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from email.utils import getaddresses

import email_reply_service as REPLY
import email_bounce_service as BOUNCE
import multi_sales_inbound as INBOX
import multi_sales_mailbox as MAIL
import multi_sales_imap_attestation_m710 as ATTESTATION
import multi_sales_legacy_transport_provenance_m714 as LEGACY_PROVENANCE
import multi_sales_imap_integrity_m708 as INTEGRITY
from db import now_str


class InboundApplyError(RuntimeError):
    pass


def _email(value) -> str:
    addr = str(value or "").strip().lower()
    if "@" in addr:
        local, domain = addr.rsplit("@", 1)
        if len(local) >= 2 and local.startswith('"') and local.endswith('"'):
            local = local[1:-1]
        addr = f"{local}@{domain}"
    return addr


def _non_customer_inbound(record:dict, mailbox_address:str) -> str|None:
    """Recognize internal copies and known service notices before reply matching."""
    sender=_email(record.get("from_addr"))
    if not sender or "@" not in sender:
        return None
    sender_local,sender_domain=sender.rsplit("@",1)
    mailbox=_email(mailbox_address)
    mailbox_domain=mailbox.rsplit("@",1)[1] if "@" in mailbox else ""
    if mailbox_domain and sender_domain==mailbox_domain:
        return "internal_company_sender"
    if sender_domain in {"email.hostinger.com","email.meta.com"}:
        return "known_mail_service_notification"
    if sender_local in {"no-reply","noreply","do-not-reply","donotreply"}:
        return "no_reply_sender"
    auto_submitted=str(record.get("auto_submitted") or "").strip().lower()
    if auto_submitted and auto_submitted not in {"no","false","none"}:
        return "auto_submitted_message"
    return None


def _mid(value) -> str:
    return str(value or "").strip().strip("<>").lower()


def _addresses(value) -> set[str]:
    """Read transport arrays and RFC To/CC headers with names and commas.

    A match still requires the unique original Message-ID and owned mailbox.
    """
    if isinstance(value, str):
        headers = [value]
    elif isinstance(value, list):
        headers = [item if isinstance(item, str) else str(
            item.get("address") or item.get("email") or item.get("addr") or "")
            for item in value if isinstance(item, (str, dict))]
    else:
        return set()
    return {_email(address) for _, address in getaddresses(headers)
            if "@" in address and not any(ch.isspace() for ch in address)}


def _original(conn: sqlite3.Connection, *, account_id: str, owner_user_id: str,
              reference: str) -> tuple[dict | None, str]:
    mid = _mid(reference)
    if not mid:
        return None,"no_original_message_id"
    matches = [dict(row) for row in conn.execute(
        """SELECT e.* FROM email_outbox e
           WHERE e.status IN ('sent','sent_archive_failed')
             AND e.smtp_message_id IS NOT NULL""",
    ).fetchall() if _mid(row["smtp_message_id"]) == mid]
    if len(matches) != 1:
        return None,"original_message_not_unique_or_missing"
    outbox=matches[0]
    if outbox.get("mailbox_account_id") != account_id:
        # A missing historical account must not be silently rewritten.
        # Only exact independent physical SMTP queue proof permits matching.
        if (outbox.get("mailbox_account_id") is not None
            or not LEGACY_PROVENANCE.proves_original(
                conn,account_id=account_id,owner_user_id=owner_user_id,
                outbox=outbox)):
            return None,"original_sender_mailbox_mismatch"
    if outbox.get("sales_owner_user_id") != owner_user_id:
        return None,"original_sales_owner_mismatch"
    if outbox.get("transport_job_account_id") not in (None,account_id):
        return None,"original_transport_queue_mismatch"
    customer=conn.execute("SELECT owner_user_id,excluded,merged_into FROM customers WHERE id=?",
                          (outbox["customer_id"],)).fetchone()
    if not customer or customer[0]!=owner_user_id or customer[1] or customer[2]:
        return None,"customer_owner_changed_or_contact_blocked"
    return outbox,"verified_original"


def _verified_inbound_continuation(conn, account_id: str, owner_user_id: str,
                                   item: dict) -> tuple[dict | None, str]:
    """Recognize an external mail-client continuation of a previously ingested reply."""
    sender=_email(item.get("from_addr"))
    refs={_mid(value) for value in item.get("references") or [] if _mid(value)}
    subject=REPLY._subject(item.get("subject"))
    if not sender or not refs or not subject:
        return None,"inbound_continuation_missing_evidence"
    customers=conn.execute(
        """SELECT DISTINCT c.id FROM contacts ct JOIN customers c ON c.id=ct.customer_id
           WHERE lower(trim(COALESCE(ct.email,'')))=?""",(sender,)).fetchall()
    if len(customers)!=1:
        return None,"inbound_continuation_sender_ambiguous"
    customer_id=customers[0][0]
    customer=conn.execute(
        "SELECT owner_user_id,excluded,merged_into FROM customers WHERE id=?",
        (customer_id,),).fetchone()
    if not customer or customer[0]!=owner_user_id or customer[1] or customer[2]:
        return None,"inbound_continuation_owner_mismatch"
    matched=REPLY._match(conn,item)
    if matched.get("status")!="applied" or matched.get("customer_id")!=customer_id:
        return None,"inbound_continuation_legacy_conflict"
    message_id=_mid(item.get("message_id"))
    if not message_id:
        return None,"inbound_continuation_missing_message_id"
    existing=conn.execute(
        "SELECT customer_id FROM email_inbound WHERE message_id_norm=?",
        (message_id,),).fetchone()
    if existing and existing[0]!=customer_id:
        return None,"message_id_already_assigned_other_customer"
    previous=conn.execute(
        """SELECT i.*,e.channel event_channel,e.direction event_direction,
                  e.event_type event_type,e.source event_source,
                  e.message_id event_message_id,e.subject event_subject,
                  e.body event_body,e.source_hash event_source_hash
           FROM email_inbound i JOIN events e ON e.id=i.event_id
           JOIN email_account_message_receipts r ON r.event_id=i.event_id
           WHERE i.customer_id=? AND i.mailbox_account_id=?
             AND i.from_addr=? AND i.kind='reply' AND i.match_status='applied'
             AND i.ai_ignored_at IS NULL AND i.imap_folder=?
             AND r.account_id=? AND r.stream='replies' AND r.folder='INBOX'
             AND r.uidvalidity=i.imap_uidvalidity AND r.uid=CAST(i.imap_uid AS INTEGER)
           ORDER BY i.received_at_bj DESC LIMIT 30""",
        (customer_id,account_id,sender,f"acct:{account_id}:INBOX",account_id),
    ).fetchall()
    for row in previous:
        prior=dict(row)
        if _mid(prior.get("message_id")) not in refs:
            continue
        if (prior["event_channel"]!="email" or prior["event_direction"]!="in"
                or prior["event_type"]!="客户回复"
                or prior["event_source"]!="Email MCP IMAP回复同步"):
            continue
        if REPLY._subject(prior.get("subject"))!=subject:
            continue
        if str(prior.get("received_at_bj") or "")>=str(item.get("received_at_bj") or ""):
            continue
        event={"message_id":prior["event_message_id"],
               "subject":prior["event_subject"],"body":prior["event_body"],
               "source_hash":prior["event_source_hash"]}
        try:
            INTEGRITY.check_linked_event(prior,event,require_legacy_hash=True)
        except INTEGRITY.ReceiptIntegrityError:
            continue
        return {"customer_id":customer_id},"verified_inbound_thread_continuation"
    return None,"inbound_continuation_prior_reply_unverified"


def _reply_match(conn, account_id: str, owner_user_id: str,
                 mailbox: str, item: dict) -> tuple[dict | None,str]:
    if _email(item.get("from_addr")) == mailbox:
        return None,"self_sent_mail"
    if mailbox not in _addresses(item.get("to")) | _addresses(item.get("cc")):
        return None,"receiving_mailbox_not_in_envelope"
    # Prefer exact original SMTP evidence, or a verified prior inbound thread.
    original, reason=_original(
        conn,account_id=account_id,owner_user_id=owner_user_id,
        reference=item.get("in_reply_to"),
    )
    if not original:
        if reason in {"no_original_message_id","original_message_not_unique_or_missing"}:
            continuation,continued_reason=_verified_inbound_continuation(
                conn,account_id,owner_user_id,item)
            if continuation:
                return continuation,continued_reason
        return None,reason
    sender=_email(item.get("from_addr"))
    recipient_addresses=_addresses(original.get("to_addr")) | _addresses(original.get("cc"))
    contacts={_email(row[0]) for row in conn.execute(
        "SELECT email FROM contacts WHERE customer_id=? AND email IS NOT NULL",
        (original["customer_id"],),
    )}
    if sender not in recipient_addresses | contacts:
        return None,"reply_sender_not_known_for_customer"
    matched=REPLY._match(conn,item)
    if matched.get("status") != "applied" or matched.get("customer_id") != original["customer_id"]:
        return None,"legacy_thread_match_conflict"
    if matched.get("outbox_id") != original["id"]:
        return None,"legacy_thread_matched_different_outbox"
    if _mid(item.get("message_id")):
        existing=conn.execute(
            "SELECT customer_id FROM email_inbound WHERE message_id_norm=?",
            (_mid(item["message_id"]),),
        ).fetchone()
        if existing and existing[0] not in (None,original["customer_id"]):
            return None,"message_id_already_assigned_other_customer"
    return original,"verified_thread_and_sender"


def _resolve_bounce_evidence(conn, account_id: str, owner_user_id: str,
                             evidence: dict) -> tuple[dict, str | None]:
    """Normalize quoted local-parts and resolve unambiguous single-recipient forwarded bounces.

    Never collapses multi-recipient/CC outbound emails: only when the verified
    original outbox has a single envelope recipient can a forwarded-target DNC
    bounce (e.g. mailbox full on internal forward target) be attributed back to
    that single original recipient.
    """
    item = dict(evidence)
    raw_rcpt = str(item.get("recipient") or "").strip()
    norm_rcpt = _email(raw_rcpt)
    if norm_rcpt:
        item["recipient"] = norm_rcpt
    if not item.get("original_message_id"):
        return item, None
    original, _ = _original(
        conn, account_id=account_id, owner_user_id=owner_user_id,
        reference=item.get("original_message_id"),
    )
    if not original:
        return item, None
    envelope = _addresses(original.get("to_addr")) | _addresses(original.get("cc"))
    if norm_rcpt and norm_rcpt in envelope:
        if item.get("original_recipient_confirmed") is not True:
            item["original_recipient_confirmed"] = True
            return item, "verified_bounce_envelope_confirmed"
        return item, None
    if (norm_rcpt and len(envelope) == 1
            and BOUNCE.classify_permanent_bounce(item).get("recipient_invalid")):
        orig_addr = next(iter(envelope))
        diag = str(item.get("diagnostic") or "").strip()
        tag = f"[forwarded_target={norm_rcpt}]"
        if tag not in diag:
            diag = f"{diag} {tag}".strip()
        item["recipient"] = orig_addr
        item["diagnostic"] = diag
        item["original_recipient_confirmed"] = True
        return item, "verified_bounce_forwarded_single_recipient"
    return item, None


def _bounce_match(conn, account_id: str, owner_user_id: str, evidence: dict):
    if evidence.get("original_recipient_confirmed") is not True:
        return None,"recipient_unconfirmed"
    original, reason=_original(
        conn, account_id=account_id,owner_user_id=owner_user_id,
        reference=evidence.get("original_message_id"),
    )
    if not original:
        return None,reason
    recipient=_email(evidence.get("recipient"))
    if recipient not in _addresses(original.get("to_addr")) | _addresses(original.get("cc")):
        return None,"bounce_recipient_not_in_original_envelope"
    matched=BOUNCE._find_outbound(conn,evidence)
    if matched.get("status")!="applied" or (matched.get("outbox") or {}).get("id")!=original["id"]:
        return None,"bounce_thread_match_conflict"
    return original,"verified_bounce"


def _quarantine(conn, owner_user_id: str, account_id: str, stream: str,
                folder: str, uidvalidity: str, uid: int, reason: str, record: dict,
                *, attestation=None):
    # Assign review evidence to the verified receiving mailbox owner. This is
    # review-only: it does not change customer ownership or create CRM activity.
    evidence=dict(record)
    if attestation:
        evidence["_imap_receipt_proof"]=attestation
    conn.execute(
        """INSERT INTO email_account_inbound_review(
           account_id,stream,folder,uidvalidity,uid,reason,evidence_json,assigned_user_id)
           VALUES(?,?,?,?,?,?,?,?)
           ON CONFLICT(account_id,stream,folder,uidvalidity,uid) DO NOTHING""",
        (account_id,stream,folder,uidvalidity,uid,reason,
         json.dumps(evidence,ensure_ascii=False,sort_keys=True,default=str),
         owner_user_id),
    )


def recover_signed_review_continuations(conn: sqlite3.Connection, *,
                                        owner_user_id: str,account_id: str,
                                        stream: str,folder: str,
                                        signed_scan: dict,limit: int=10) -> int:
    """Replay previously quarantined signed UIDs after verifying their thread.

    Called inside the normal inbox worker lease transaction, with no cursor
    rewind and no sends. Unknown/ambiguous items remain review-only.
    """
    if (stream!="replies" or folder!="INBOX" or not signed_scan.get("ok")
            or signed_scan.get("attestation_verified") is not True):
        return 0
    mailbox=MAIL.bound_mailbox(conn,owner_user_id,account_id)
    rows=conn.execute(
        """SELECT q.* FROM email_account_inbound_review q
           JOIN email_account_message_receipts r
             ON r.account_id=q.account_id AND r.stream=q.stream
             AND r.folder=q.folder AND r.uidvalidity=q.uidvalidity AND r.uid=q.uid
           WHERE q.account_id=? AND q.stream='replies' AND q.folder=?
             AND q.status='needs_review' AND r.event_id IS NULL
             AND q.reason IN ('original_message_not_unique_or_missing',
                              'no_original_message_id')
           ORDER BY q.created_at ASC LIMIT ?""",
        (account_id,folder,max(1,min(limit,10))),).fetchall()
    recovered=0
    for row in rows:
        review=dict(row)
        try:
            item=json.loads(review.get("evidence_json") or "{}")
        except (TypeError,ValueError):
            continue
        proof=item.pop("_imap_receipt_proof",None)
        if not (isinstance(proof,dict) and proof.get("verified") is True
                and proof.get("version")==signed_scan.get("attestation_version")
                and proof.get("key_id")==signed_scan.get("attestation_key_id")
                and isinstance(proof.get("scan_sha256"),str)
                and len(proof["scan_sha256"])==64):
            continue
        if _non_customer_inbound(item,_email(mailbox["address_normalized"])):
            continue
        if item.get("kind") not in {"reply","auto_reply"}:
            continue
        record={**item,"folder":f"acct:{account_id}:{folder}",
                "imap_uidvalidity":review["uidvalidity"],"uid":str(review["uid"])}
        _,reason=_reply_match(conn,account_id,owner_user_id,
                              _email(mailbox["address_normalized"]),record)
        if reason!="verified_inbound_thread_continuation":
            continue
        conn.execute("SAVEPOINT recovery_inbound_item")
        try:
            applied=REPLY.ingest_reply(conn,record)
            if (applied.get("match_status")!="applied" or not applied.get("event_id")):
                raise InboundApplyError("Recovered reply identity changed")
            if not applied.get("duplicate"):
                conn.execute("UPDATE email_inbound SET mailbox_account_id=? WHERE id=?",
                             (account_id,applied["id"]))
            updated=conn.execute(
                """UPDATE email_account_message_receipts SET event_id=?
                   WHERE account_id=? AND stream=? AND folder=?
                     AND uidvalidity=? AND uid=? AND event_id IS NULL""",
                (applied["event_id"],account_id,stream,folder,
                 review["uidvalidity"],review["uid"]),).rowcount
            if updated!=1:
                raise InboundApplyError("Recovered receipt already resolved")
            conn.execute(
                """UPDATE activity_attribution SET channel_account_id=?,
                   attribution_method='signed_imap_account_inbound'
                   WHERE event_id=? AND sales_owner_user_id=?""",
                (account_id,applied["event_id"],owner_user_id))
            conn.execute(
                """UPDATE email_account_inbound_review
                   SET status='recovered',linked_customer_id=?,resolved_at=?,
                       resolution_reason='verified_inbound_thread_continuation'
                   WHERE account_id=? AND stream=? AND folder=?
                     AND uidvalidity=? AND uid=? AND status='needs_review'""",
                (applied["customer_id"],now_str(),account_id,stream,folder,
                 review["uidvalidity"],review["uid"]),)
            conn.execute("RELEASE SAVEPOINT recovery_inbound_item")
            recovered+=1
        except Exception:
            conn.execute("ROLLBACK TO SAVEPOINT recovery_inbound_item")
            conn.execute("RELEASE SAVEPOINT recovery_inbound_item")
            raise
    return recovered


def _unique_sent_outbox_for_bounce(conn: sqlite3.Connection, *,
                                   account_id: str, owner_user_id: str,
                                   recipient: str, bounced_at: str | None) -> dict | None:
    """Resolve an unambiguous sent outbox row when an external DSN omitted Message-ID."""
    target = _email(recipient)
    if not target:
        return None
    rows = [
        dict(r) for r in conn.execute(
            """SELECT e.* FROM email_outbox e
               JOIN customers c ON c.id=e.customer_id
               WHERE e.status IN ('sent','sent_archive_failed')
                 AND e.smtp_message_id IS NOT NULL
                 AND e.sales_owner_user_id=?
                 AND (e.mailbox_account_id=? OR e.mailbox_account_id IS NULL)
                 AND c.owner_user_id=? AND IFNULL(c.excluded,0)=0 AND c.merged_into IS NULL
               ORDER BY COALESCE(e.sent_at, e.created_at) DESC, e.id DESC""",
            (owner_user_id, account_id, owner_user_id),
        ).fetchall()
        if target in (_addresses(r["to_addr"]) | _addresses(r["cc"]))
    ]
    if not rows:
        return None
    bounced_key = str(bounced_at or "")[:19]
    if bounced_key:
        prior = [r for r in rows if str(r.get("sent_at") or "")[:19] <= bounced_key]
        if len(prior) == 1:
            return prior[0]
        if len(prior) > 1:
            try:
                from datetime import datetime, timedelta
                b_dt = datetime.strptime(bounced_key, "%Y-%m-%d %H:%M:%S")
                recent = [
                    r for r in prior
                    if r.get("sent_at")
                    and (b_dt - datetime.strptime(str(r["sent_at"])[:19], "%Y-%m-%d %H:%M:%S")) <= timedelta(days=7)
                ]
                if len(recent) == 1:
                    return recent[0]
            except ValueError:
                pass
    return rows[0] if len(rows) == 1 else None


def recover_signed_review_bounces(conn: sqlite3.Connection, *,
                                  owner_user_id: str, account_id: str,
                                  stream: str, folder: str,
                                  signed_scan: dict, limit: int = 20) -> int:
    """Replay previously quarantined signed bounce UIDs once outbound proof exists.

    Handles the fast-bounce race (DSN arrived before result poller wrote sent +
    smtp_message_id), unambiguous recipient-only matches when external MTAs strip
    Original-Message-ID, and recipient_unconfirmed when our own immutable outbox
    envelope proves the recipient. Never rewinds IMAP cursors or sends mail.
    """
    if (stream != "bounces" or folder != "INBOX" or not signed_scan.get("ok")
            or signed_scan.get("attestation_verified") is not True):
        return 0
    rows = conn.execute(
        """SELECT q.* FROM email_account_inbound_review q
           JOIN email_account_message_receipts r
             ON r.account_id=q.account_id AND r.stream=q.stream
            AND r.folder=q.folder AND r.uidvalidity=q.uidvalidity AND r.uid=q.uid
           WHERE q.account_id=? AND q.stream='bounces' AND q.folder=?
             AND q.status='needs_review' AND r.event_id IS NULL
             AND q.reason IN (
                 'original_message_not_unique_or_missing',
                 'no_original_message_id',
                 'original_sender_mailbox_mismatch',
                 'recipient_unconfirmed',
                 'bounce_recipient_not_in_original_envelope'
             )
           ORDER BY q.created_at ASC LIMIT ?""",
        (account_id, folder, max(1, min(int(limit), 50))),
    ).fetchall()
    recovered = 0
    for row in rows:
        review = dict(row)
        try:
            item = json.loads(review.get("evidence_json") or "{}")
        except (TypeError, ValueError):
            continue
        proof = item.pop("_imap_receipt_proof", None)
        if not (isinstance(proof, dict) and proof.get("verified") is True
                and proof.get("version") == signed_scan.get("attestation_version")
                and proof.get("key_id") == signed_scan.get("attestation_key_id")
                and isinstance(proof.get("scan_sha256"), str)
                and len(proof["scan_sha256"]) == 64):
            continue
        if item.get("kind") != "bounce" or not item.get("bounces"):
            continue
        valid = []
        resolution = "verified_bounce_recovered"
        for raw_evidence in item["bounces"]:
            evidence = {
                **dict(raw_evidence),
                "folder": f"acct:{account_id}:{folder}",
                "imap_uidvalidity": review["uidvalidity"],
                "uid": str(review["uid"]),
            }
            evidence, resolved_hint = _resolve_bounce_evidence(
                conn, account_id, owner_user_id, evidence,
            )
            if resolved_hint:
                resolution = resolved_hint
            orig, reason = _bounce_match(conn, account_id, owner_user_id, evidence)
            if reason == "no_original_message_id" and evidence.get("recipient"):
                bounced_ts = evidence.get("bounced_at")
                if not bounced_ts and isinstance(proof.get("issued_at"), (int, float)):
                    from datetime import datetime, timezone, timedelta
                    bounced_ts = datetime.fromtimestamp(
                        int(proof["issued_at"]), timezone(timedelta(hours=8))
                    ).strftime("%Y-%m-%d %H:%M:%S")
                cand = _unique_sent_outbox_for_bounce(
                    conn, account_id=account_id, owner_user_id=owner_user_id,
                    recipient=evidence.get("recipient"),
                    bounced_at=bounced_ts,
                )
                if cand:
                    evidence = {
                        **evidence,
                        "bounced_at": evidence.get("bounced_at") or bounced_ts,
                        "original_message_id": cand["smtp_message_id"],
                        "original_subject": evidence.get("original_subject") or cand.get("subject"),
                        "original_recipient_confirmed": True,
                    }
                    orig, reason = _bounce_match(conn, account_id, owner_user_id, evidence)
                    resolution = "verified_bounce_unique_recipient_match"
            if reason != "verified_bounce" or not orig:
                valid = []
                break
            valid.append((evidence, orig))
        if not valid or len(valid) != len(item["bounces"]):
            continue
        conn.execute("SAVEPOINT recovery_bounce_item")
        try:
            event_id = None
            linked_customer_id = valid[0][1].get("customer_id")
            for evidence, _ in valid:
                applied = BOUNCE.ingest_bounce(conn, evidence)
                if applied.get("id") and not applied.get("duplicate"):
                    conn.execute(
                        "UPDATE email_bounces SET mailbox_account_id=? WHERE id=? AND mailbox_account_id IS NULL",
                        (account_id, applied["id"]),
                    )
                if (applied.get("match_status") not in {"applied", "temporary_applied"}
                        and not applied.get("duplicate")):
                    raise InboundApplyError("Recovered bounce match mismatch")
                event_id = applied.get("event_id") or event_id
                linked_customer_id = applied.get("customer_id") or linked_customer_id
            if event_id:
                conn.execute(
                    """UPDATE email_account_message_receipts SET event_id=?
                       WHERE account_id=? AND stream=? AND folder=?
                         AND uidvalidity=? AND uid=? AND event_id IS NULL""",
                    (event_id, account_id, stream, folder, review["uidvalidity"], review["uid"]),
                )
                conn.execute(
                    """UPDATE activity_attribution SET channel_account_id=?,
                       attribution_method='signed_imap_account_inbound'
                       WHERE event_id=? AND sales_owner_user_id=?""",
                    (account_id, event_id, owner_user_id),
                )
            conn.execute(
                """UPDATE email_account_inbound_review
                   SET status='recovered', linked_customer_id=?, resolved_at=?,
                       resolution_reason=?
                   WHERE account_id=? AND stream=? AND folder=?
                     AND uidvalidity=? AND uid=? AND status='needs_review'""",
                (linked_customer_id, now_str(), resolution,
                 account_id, stream, folder, review["uidvalidity"], review["uid"]),
            )
            conn.execute("RELEASE SAVEPOINT recovery_bounce_item")
            recovered += 1
        except Exception:
            conn.execute("ROLLBACK TO SAVEPOINT recovery_bounce_item")
            conn.execute("RELEASE SAVEPOINT recovery_bounce_item")
            raise
    return recovered


def process_batch(conn: sqlite3.Connection, *, owner_user_id: str,
                  account_id: str, stream: str, folder: str="INBOX",
                  limit: int=25, transport=None) -> dict:
    """Caller must opt into this staging processor explicitly.

    This function does NOT run from the legacy background poller. The caller
    owns the connection; successful per-item savepoints are left for its commit.
    Errors roll back only the current item and stop, preserving its cursor.
    """
    if os.environ.get("CRM_MULTI_INBOUND_APPLY_ENABLED")!="1":
        raise InboundApplyError("Account-scoped inbound application remains disabled")
    if os.environ.get("CRM_MULTI_USER_AUTH")!="1":
        # The live 4180 native multi-employee router explicitly keeps the
        # conflicting legacy CRM_MULTI_USER_AUTH=0. Never turn it on to
        # activate inbound. Instead require a per-mailbox staged allowlist.
        allowed={x.strip() for x in os.environ.get(
            "CRM_MULTI_INBOUND_ACCOUNT_IDS","").split(",") if x.strip()}
        if (os.environ.get("CRM_MULTI_USER_AUTH")!="0"
                or os.environ.get("CRM_NATIVE_EMPLOYEE_ROUTING")!="1"
                or os.environ.get("CRM_ACTIVE_COMPANY")!="LANJING"
                or not allowed or "*" in allowed or account_id not in allowed):
            raise InboundApplyError("Native account-scoped inbox not commissioned")
    batch=INBOX.read_batch(conn,owner_user_id=owner_user_id,account_id=account_id,
                           stream=stream,folder=folder,limit=limit,transport=transport)
    # Independent ingestion boundary: a caller/adapter must not bypass the
    # M710 signed-batch requirement merely by returning forged read_batch
    # fields. The original transport verifies the Ed25519 signature. Here we
    # re-check the exact account's current public policy before any write.
    pinfile=os.environ.get("LANJING_IMAP_TRUSTED_KEYS_FILE") or str(
        Path(__file__).resolve().parents[1]/
        "runtime/imap_attestation_public_keys.json")
    pin=ATTESTATION.load_pin(pinfile,account_id)
    signed=bool(batch.get("attestation_verified"))
    if signed:
        if (not pin or batch.get("attestation_version")!=ATTESTATION.VERSION
            or batch.get("attestation_key_id")!=ATTESTATION.key_id(pin)
            or not batch.get("attestation_scan_sha256")):
            raise InboundApplyError(
                "Physical IMAP batch signature proof missing or inconsistent")
    elif (pin and (ATTESTATION.signing_required(pinfile,account_id)
                   or os.environ.get(
                       "LANJING_IMAP_ATTESTATION_REQUIRE_SIGNED")=="1")):
        raise InboundApplyError(
            "Signed IMAP mailbox cannot process an unsigned batch")
    receipt_proof=({
        "verified":True,
        "version":batch["attestation_version"],
        "key_id":batch["attestation_key_id"],
        "issued_at":batch["attestation_issued_at"],
        "scan_sha256":batch["attestation_scan_sha256"],
    } if signed else None)
    mailbox=MAIL.bound_mailbox(conn,owner_user_id,account_id)
    summary={"ok":True,"account_id":account_id,"stream":stream,
             "checked":0,"applied":0,"quarantined":0,"ignored":0,"duplicates":0,
             "after_uid":batch["after_uid"],"last_uid":batch["after_uid"],
             "attestation_verified":signed,
             "attestation_version":batch.get("attestation_version"),
             "attestation_key_id":batch.get("attestation_key_id"),
             "attestation_issued_at":batch.get("attestation_issued_at"),
             "attestation_scan_sha256":batch.get("attestation_scan_sha256")}
    # Release of a top-level SQLite SAVEPOINT commits immediately. Explicitly
    # begin one caller-owned transaction *after* the remote IMAP read but
    # before the first item, so a revoked account, expired lease, or changed
    # owner discovered by the worker at the end rolls back ALL business
    # effects and cursor changes. Direct callers retain the same commit right.
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    for raw in batch["records"]:
        uid=int(raw["uid"])
        if raw.get("kind")=="error" or (raw.get("error") and raw.get("kind") not in {"unparsed_bounce"}):
            summary.update(ok=False,error=f"IMAP UID {uid}: unreadable or uncertain transport record")
            break
        conn.execute("SAVEPOINT account_inbound_item")
        try:
            seen=conn.execute(
                """SELECT 1 FROM email_account_message_receipts
                   WHERE account_id=? AND stream=? AND folder=? AND uidvalidity=? AND uid=?""",
                (account_id,stream,folder,batch["uidvalidity"],uid),
            ).fetchone()
            if seen:
                summary["duplicates"]+=1
            else:
                record=dict(raw)
                event_id=None
                reason=None
                ignored_record=False
                if stream=="replies":
                    kind=record.get("kind")
                    non_customer_reason=_non_customer_inbound(
                        record,mailbox.get("address_normalized",""))
                    if kind in {"bounce","unparsed_bounce","ignored"} or non_customer_reason:
                        # The same INBOX UID is also visited by the bounces
                        # stream. Internal copies and known service notices are
                        # receipts only, never customer replies or review work.
                        ignored_record=True
                    elif kind not in {"reply","auto_reply"}:
                        reason="unsupported_or_non_customer_inbound"
                    else:
                        item={**record,"folder":f"acct:{account_id}:{folder}",
                              "imap_uidvalidity":batch["uidvalidity"],"uid":str(uid)}
                        _,reason=_reply_match(conn,account_id,owner_user_id,
                                               _email(mailbox["address_normalized"]),item)
                        if reason in {"verified_thread_and_sender",
                                      "verified_inbound_thread_continuation"}:
                            applied=REPLY.ingest_reply(conn,item)
                            if applied.get("id") and not applied.get("duplicate"):
                                conn.execute("UPDATE email_inbound SET mailbox_account_id=? "
                                             "WHERE id=? AND mailbox_account_id IS NULL",
                                             (account_id,applied["id"]))

                            if applied.get("match_status")!="applied" and not applied.get("duplicate"):
                                raise InboundApplyError("Reply match changed after verification")
                            event_id=applied.get("event_id")
                            if applied.get("duplicate"):
                                summary["duplicates"]+=1
                            else:
                                summary["applied"]+=1
                elif stream=="bounces":
                    kind=record.get("kind")
                    if kind in {"reply","auto_reply","ignored"}:
                        # Replies and known non-DSN messages are handled by
                        # their own stream or intentionally ignored.
                        ignored_record=True
                    elif kind!="bounce" or not record.get("bounces"):
                        reason="unsupported_or_unparsed_bounce"
                    else:
                        valid=[]
                        for raw_evidence in record["bounces"]:
                            evidence={**dict(raw_evidence),
                                      "folder":f"acct:{account_id}:{folder}",
                                      "imap_uidvalidity":batch["uidvalidity"],"uid":str(uid)}
                            evidence, _ = _resolve_bounce_evidence(
                                conn, account_id, owner_user_id, evidence,
                            )
                            _, reason=_bounce_match(conn,account_id,owner_user_id,evidence)
                            if reason!="verified_bounce":break
                            valid.append(evidence)
                        if len(valid)==len(record["bounces"]) and valid:
                            reason="verified_bounce"
                            for evidence in valid:
                                applied=BOUNCE.ingest_bounce(conn,evidence)
                                if applied.get("id") and not applied.get("duplicate"):
                                    conn.execute("UPDATE email_bounces SET mailbox_account_id=? "
                                                 "WHERE id=? AND mailbox_account_id IS NULL",
                                                 (account_id,applied["id"]))

                                if applied.get("match_status") not in {"applied","temporary_applied"} and not applied.get("duplicate"):
                                    raise InboundApplyError("Bounce result mismatch after verification")
                                if applied.get("duplicate"):
                                    summary["duplicates"]+=1
                                else:
                                    summary["applied"]+=1
                                event_id=applied.get("event_id") or event_id
                else:
                    raise InboundApplyError("Unrecognized IMAP stream")
                if reason not in {"verified_thread_and_sender",
                                  "verified_inbound_thread_continuation","verified_bounce"}:
                    if reason:
                        _quarantine(conn,owner_user_id,account_id,stream,folder,
                                    batch["uidvalidity"],uid,reason,record,
                                    attestation=receipt_proof)
                        summary["quarantined"]+=1
                    elif ignored_record:
                        summary["ignored"]+=1
                if event_id:
                    conn.execute(
                        """UPDATE activity_attribution
                           SET channel_account_id=?,attribution_method=?
                           WHERE event_id=? AND sales_owner_user_id=?""",
                        (account_id,
                         ("signed_imap_account_inbound" if signed
                          else "verified_account_inbound"),event_id,owner_user_id),
                    )
                INBOX.mark_processed(conn,account_id=account_id,stream=stream,
                                     folder=folder,uidvalidity=batch["uidvalidity"],
                                     uid=uid,event_id=event_id)
            conn.execute("RELEASE SAVEPOINT account_inbound_item")
            summary["last_uid"]=uid
            summary["checked"]+=1
        except Exception as exc:
            conn.execute("ROLLBACK TO SAVEPOINT account_inbound_item")
            conn.execute("RELEASE SAVEPOINT account_inbound_item")
            summary.update(ok=False,error=f"UID {uid}: {type(exc).__name__}: {exc}")
            break
    return summary
