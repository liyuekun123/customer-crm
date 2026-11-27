"""Operator-only recovery of an already signed, quarantined legacy reply.

Never fetch IMAP, infer a customer, alter old sent mail, or initiate SMTP.
The original scan was signature-checked before quarantine; this operation
checks its persisted proof against the *current* mandatory account pin and
re-runs all current ownership, physical-queue and thread match gates.
"""
from __future__ import annotations

import json
import re
import sqlite3
import uuid
from pathlib import Path

import email_reply_service as REPLY
import multi_sales_imap_attestation_m710 as SIGN
import multi_sales_inbound_pipeline as PIPE
import multi_sales_mailbox as MAIL
from db import now_str


class RecoveryRefused(ValueError):
    pass


def recover(conn:sqlite3.Connection,*,account_id:str,owner_user_id:str,
            folder:str,uidvalidity:str,uid:int,expected_customer_id:str,
            expected_outbox_id:str,expected_sender:str) -> dict:
    """Recover one explicitly named UID; caller must not have an open transaction.

    An idempotent second call returns the existing event only if the same
    signed review was previously resolved for the same expected customer.
    """
    if conn.in_transaction:
        raise RecoveryRefused("Recovery requires an independent transaction")
    conn.execute("BEGIN IMMEDIATE")
    try:
        review=conn.execute(
            """SELECT * FROM email_account_inbound_review
               WHERE account_id=? AND stream='replies' AND folder=?
                 AND uidvalidity=? AND uid=?""",
            (account_id,folder,uidvalidity,int(uid)),
        ).fetchone()
        if not review:
            raise RecoveryRefused("Quarantined signed reply not found")
        review=dict(review)
        if (review["reason"]!="original_sender_mailbox_mismatch"
                or review["assigned_user_id"]!=owner_user_id):
            raise RecoveryRefused("Wrong quarantine reason or owner")
        if review["status"]=="recovered":
            row=conn.execute(
                """SELECT i.event_id,i.customer_id,i.outbox_id
                   FROM email_inbound i JOIN email_account_message_receipts r
                     ON r.event_id=i.event_id
                   WHERE r.account_id=? AND r.stream='replies' AND r.folder=?
                     AND r.uidvalidity=? AND r.uid=?""",
                (account_id,folder,uidvalidity,int(uid)),
            ).fetchone()
            if (not row or not row[0] or row[1]!=expected_customer_id
                    or row[2]!=expected_outbox_id
                    or review["linked_customer_id"]!=expected_customer_id):
                raise RecoveryRefused("Previously recovered state is inconsistent")
            conn.commit()
            return {"recovered":False,"duplicate":True,"event_id":row[0],
                    "customer_id":row[1],"outbox_id":row[2]}
        if review["status"]!="needs_review":
            raise RecoveryRefused("Review was already resolved")
        try:
            evidence=json.loads(review["evidence_json"])
        except (TypeError,ValueError) as exc:
            raise RecoveryRefused("Stored IMAP evidence is invalid") from exc
        proof=evidence.get("_imap_receipt_proof")
        pinfile=str(Path(__file__).resolve().parents[1]/
                    "runtime/imap_attestation_public_keys.json")
        import os
        pinfile=os.environ.get("LANJING_IMAP_TRUSTED_KEYS_FILE") or pinfile
        try:
            pin=SIGN.load_pin(pinfile,account_id)
            signed_required=SIGN.signing_required(pinfile,account_id)
        except (OSError,ValueError,TypeError) as exc:
            raise RecoveryRefused("Mandatory signature pin unavailable") from exc
        if (not pin or not signed_required or not isinstance(proof,dict)
                or proof.get("verified") is not True
                or proof.get("version")!=SIGN.VERSION
                or proof.get("key_id")!=SIGN.key_id(pin)
                or not re.fullmatch(r"[a-f0-9]{64}",
                                    str(proof.get("scan_sha256") or ""))
                or not isinstance(proof.get("issued_at"),int)
                or proof["issued_at"]<=0):
            raise RecoveryRefused("Persisted signed-IMAP verification proof not trusted")
        if (str(evidence.get("uid"))!=str(int(uid))
                or evidence.get("kind")!="reply"
                or str(evidence.get("from_addr") or "").strip().lower()
                   !=expected_sender.strip().lower()):
            raise RecoveryRefused("Stored UID, kind or sender differs from request")
        receipt=conn.execute(
            """SELECT event_id FROM email_account_message_receipts
               WHERE account_id=? AND stream='replies' AND folder=?
                 AND uidvalidity=? AND uid=?""",
            (account_id,folder,uidvalidity,int(uid)),
        ).fetchone()
        if not receipt or receipt[0] is not None:
            raise RecoveryRefused("Original signed scan receipt missing or already applied")
        mailbox=MAIL.bound_mailbox(conn,owner_user_id,account_id)
        item={**evidence,"folder":f"acct:{account_id}:{folder}",
              "imap_uidvalidity":uidvalidity,"uid":str(int(uid))}
        item.pop("_imap_receipt_proof",None)
        original,why=PIPE._reply_match(
            conn,account_id,owner_user_id,
            str(mailbox["address_normalized"]).strip().lower(),item)
        if (why!="verified_thread_and_sender" or not original
                or original["customer_id"]!=expected_customer_id
                or original["id"]!=expected_outbox_id):
            raise RecoveryRefused(f"Independent reply identity not verified: {why}")
        result=REPLY.ingest_reply(conn,item)
        if (result.get("duplicate") or result.get("match_status")!="applied"
                or result.get("customer_id")!=expected_customer_id
                or result.get("outbox_id")!=expected_outbox_id
                or not result.get("event_id")):
            raise RecoveryRefused("Canonical CRM ingestion did not create the expected reply")
        event_id=result["event_id"]
        conn.execute(
            """UPDATE email_inbound SET mailbox_account_id=?
               WHERE id=? AND mailbox_account_id IS NULL""",
            (account_id,result["id"]),
        )
        conn.execute(
            """UPDATE activity_attribution
               SET channel_account_id=?,attribution_method='signed_imap_account_inbound'
               WHERE event_id=? AND sales_owner_user_id=?""",
            (account_id,event_id,owner_user_id),
        )
        updated=conn.execute(
            """UPDATE email_account_message_receipts SET event_id=?
               WHERE account_id=? AND stream='replies' AND folder=?
                 AND uidvalidity=? AND uid=? AND event_id IS NULL""",
            (event_id,account_id,folder,uidvalidity,int(uid)),
        ).rowcount
        if updated!=1:
            raise RecoveryRefused("Signed receipt changed during recovery")
        reason="Signed historical 4192 send verified against physical queue after 4193 retirement"
        conn.execute(
            """UPDATE email_account_inbound_review
               SET status='recovered',linked_customer_id=?,
                   resolved_by_user_id=?,resolved_at=?,resolution_reason=?
               WHERE account_id=? AND stream='replies' AND folder=?
                 AND uidvalidity=? AND uid=? AND status='needs_review'""",
            (expected_customer_id,owner_user_id,now_str(),reason,
             account_id,folder,uidvalidity,int(uid)),
        )
        conn.execute(
            """INSERT INTO email_account_inbound_review_actions
               (id,account_id,stream,folder,uidvalidity,uid,actor_user_id,
                action,customer_id,reason)
               VALUES(?,?,'replies',?,?,?,?,?,?,?)""",
            (uuid.uuid4().hex,account_id,folder,uidvalidity,int(uid),
             owner_user_id,"recover_signed_legacy_reply",expected_customer_id,reason),
        )
        conn.commit()
        return {"recovered":True,"duplicate":False,"event_id":event_id,
                "inbound_id":result["id"],"customer_id":expected_customer_id,
                "outbox_id":expected_outbox_id}
    except Exception:
        conn.rollback()
        raise
