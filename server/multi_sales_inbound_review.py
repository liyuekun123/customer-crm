"""M6-05 manual triage of owner-scoped inbound review queue.

No customer mutation, new customer creation or SMTP side effects. Every
decision preserves original mailbox provenance and has an immutable action
record. Transfers assign only a review item, not customer ownership/sender.
"""
from __future__ import annotations

import json
import sqlite3
import uuid

import multi_sales_signature_settings as SIGN
from db import now_str


class ReviewDecisionError(ValueError):
    pass


def _email(value):
    return str(value or "").strip().lower()


def _non_target_stream_kind(
    stream:str,kind:str,from_addr:str|None=None,
    auto_submitted:str|None=None,mailbox_address:str|None=None,
) -> bool:
    if stream=="replies":
        if kind in {"bounce","unparsed_bounce","ignored"}:
            return True
        sender=_email(from_addr)
        if "@" in sender:
            local,domain=sender.rsplit("@",1)
            mailbox=_email(mailbox_address)
            mailbox_domain=mailbox.rsplit("@",1)[1] if "@" in mailbox else ""
            if mailbox_domain and domain==mailbox_domain:
                return True
            if domain in {"email.hostinger.com","email.meta.com"}:
                return True
            if local in {"no-reply","noreply","do-not-reply","donotreply"}:
                return True
        submitted=str(auto_submitted or "").strip().lower()
        if submitted and submitted not in {"no","false","none"}:
            return True
    if stream=="bounces":
        return kind in {"reply","auto_reply","ignored"}
    return False


def is_non_target_evidence(
    conn:sqlite3.Connection,account_id:str,stream:str,evidence:dict,
) -> bool:
    mailbox=conn.execute(
        "SELECT address_normalized FROM channel_accounts WHERE id=?",(account_id,)
    ).fetchone()
    address=mailbox[0] if mailbox else None
    return _non_target_stream_kind(
        stream,str(evidence.get("kind") or ""),evidence.get("from_addr"),
        evidence.get("auto_submitted"),address,
    )


def actionable_pending_count(conn:sqlite3.Connection,account_id:str) -> int:
    rows=conn.execute(
        """SELECT stream,evidence_json FROM email_account_inbound_review
           WHERE account_id=? AND status='needs_review'""",(account_id,)
    ).fetchall()
    total=0
    for row in rows:
        try:evidence=json.loads(row["evidence_json"] or "{}")
        except (TypeError,ValueError):evidence={}
        if not is_non_target_evidence(conn,account_id,row["stream"],evidence):
            total+=1
    return total


def _actor_allowed(conn:sqlite3.Connection, user_id:str, record:dict) -> bool:
    user=conn.execute("SELECT status FROM crm_users WHERE id=?",(user_id,)).fetchone()
    if not user or user[0]!="active":
        return False
    if record.get("assigned_user_id")==user_id:
        return True
    try:
        SIGN._owned(conn,user_id,record["account_id"])
        return True
    except SIGN.PersonalSignatureError:
        return False


def _review(conn:sqlite3.Connection, account_id:str, stream:str,
            folder:str, uidvalidity:str, uid:int) -> dict:
    if stream not in {"replies","bounces"} or not folder or not uidvalidity or int(uid)<=0:
        raise ReviewDecisionError("Invalid review identity")
    row=conn.execute(
        """SELECT * FROM email_account_inbound_review
           WHERE account_id=? AND stream=? AND folder=? AND uidvalidity=? AND uid=?""",
        (account_id,stream,folder,uidvalidity,int(uid)),
    ).fetchone()
    if not row:
        raise ReviewDecisionError("Review record not found")
    record=dict(row)
    try:evidence=json.loads(record.get("evidence_json") or "{}")
    except (TypeError,ValueError):evidence={}
    if is_non_target_evidence(conn,account_id,stream,evidence):
        raise ReviewDecisionError(
            "Message is a non-target classification for this stream; retained for audit"
        )
    return record


def list_assigned(conn:sqlite3.Connection, user_id:str,limit:int=30) -> list[dict]:
    requested=max(1,min(50,int(limit)))
    rows=conn.execute(
        """SELECT q.account_id,q.stream,q.folder,q.uidvalidity,q.uid,q.reason,
                  q.evidence_json,q.created_at,c.address_normalized mailbox_address
           FROM email_account_inbound_review q
           JOIN channel_accounts c ON c.id=q.account_id
           JOIN crm_users u ON u.id=?
           WHERE q.status='needs_review' AND u.status='active'
             AND c.company_id='LANJING' AND c.channel='email'
             AND (q.assigned_user_id=?
                  OR (q.assigned_user_id IS NULL AND EXISTS (
                    SELECT 1 FROM user_channel_bindings b
                    WHERE b.account_id=q.account_id AND b.user_id=?
                      AND b.active=1 AND b.permission='owner')))
           ORDER BY q.created_at DESC""",
        (user_id,user_id,user_id),
    )
    items=[]
    for row in rows:
        item=_project(row)
        if not _non_target_stream_kind(
            item.get("stream",""),item.get("kind",""),item.get("from_addr"),
            item.get("auto_submitted"),item.get("mailbox_address"),
        ):
            items.append(item)
            if len(items)>=requested:
                break
    return items


def _project(row) -> dict:
    d=dict(row)
    try: evidence=json.loads(d.pop("evidence_json") or "{}")
    except (ValueError,TypeError): evidence={}
    proof=evidence.get("_imap_receipt_proof")
    d["imap_receipt_signed"]=bool(
        isinstance(proof,dict) and proof.get("verified") is True and
        proof.get("version")=="m710-ed25519-imap-scan-v1")
    d["subject"]=str(evidence.get("subject") or "")[:180]
    d["from_addr"]=str(evidence.get("from_addr") or "")[:180]
    d["kind"]=str(evidence.get("kind") or "")[:25]
    d["auto_submitted"]=str(evidence.get("auto_submitted") or "")[:30]
    return d


def candidates(conn:sqlite3.Connection, *, actor_user_id:str,
               account_id:str,stream:str,folder:str,uidvalidity:str,uid:int) -> list[dict]:
    record=_review(conn,account_id,stream,folder,uidvalidity,uid)
    if record["status"]!="needs_review" or not _actor_allowed(conn,actor_user_id,record):
        raise ReviewDecisionError("Reviewer not authorized or item already resolved")
    if stream!="replies":return []
    try: evidence=json.loads(record["evidence_json"])
    except (TypeError,ValueError):return []
    sender=_email(evidence.get("from_addr"))
    if "@" not in sender:return []
    return [dict(r) for r in conn.execute(
        """SELECT DISTINCT c.id,c.name,c.owner_user_id FROM customers c
           JOIN contacts ct ON ct.customer_id=c.id
           WHERE c.owner_user_id=? AND c.excluded=0 AND c.merged_into IS NULL
             AND lower(trim(COALESCE(ct.email,'')))=?
           ORDER BY c.name LIMIT 12""",
        (actor_user_id,sender),
    )]


def decide(conn:sqlite3.Connection, *,actor_user_id:str,account_id:str,
           stream:str,folder:str,uidvalidity:str,uid:int,
           action:str, reason:str, target_user_id:str|None=None,
           customer_id:str|None=None) -> dict:
    if action not in {"ignore","transfer","link_existing"}:
        raise ReviewDecisionError("Invalid triage action")
    reason=str(reason or "").strip()
    if not reason or len(reason)>500:
        raise ReviewDecisionError("A short review reason is required")
    record=_review(conn,account_id,stream,folder,uidvalidity,uid)
    if record["status"]!="needs_review":
        raise ReviewDecisionError("Review already resolved")
    if not _actor_allowed(conn,actor_user_id,record):
        raise ReviewDecisionError("Reviewer not authorized for this mailbox item")
    now=now_str()
    target=None
    linked=None
    if action=="transfer":
        target=str(target_user_id or "").strip()
        row=conn.execute("SELECT status FROM crm_users WHERE id=?",(target,)).fetchone()
        if not row or row[0]!="active" or target==actor_user_id:
            raise ReviewDecisionError("Transfer requires another active employee")
        # Only the original receiving mailbox owner may initiate transfer;
        # a delegate cannot silently pass it through another mailbox.
        try:
            SIGN._owned(conn,actor_user_id,account_id)
        except SIGN.PersonalSignatureError as exc:
            raise ReviewDecisionError("Only receiving mailbox owner can transfer") from exc
        conn.execute(
            """UPDATE email_account_inbound_review
               SET assigned_user_id=?,resolution_reason=?
               WHERE account_id=? AND stream=? AND folder=? AND uidvalidity=? AND uid=?""",
            (target,reason,account_id,stream,folder,uidvalidity,int(uid)),
        )
    elif action=="link_existing":
        if stream!="replies":
            raise ReviewDecisionError("Bounce evidence cannot be manually assigned to customer")
        linked=str(customer_id or "").strip()
        customer=conn.execute(
            "SELECT owner_user_id,excluded,merged_into FROM customers WHERE id=?",
            (linked,),
        ).fetchone()
        if not customer or customer[0]!=actor_user_id or customer[1] or customer[2]:
            raise ReviewDecisionError("Cannot link to a customer not owned by reviewer")
        try:
            evidence=json.loads(record["evidence_json"])
        except (TypeError,ValueError):
            raise ReviewDecisionError("Inbound evidence cannot be parsed")
        sender=_email(evidence.get("from_addr"))
        if not sender or not conn.execute(
            """SELECT 1 FROM contacts WHERE customer_id=?
               AND lower(trim(COALESCE(email,'')))=? LIMIT 1""",
            (linked,sender),
        ).fetchone():
            raise ReviewDecisionError("Sender email has no exact known customer contact match")
        # Manual link is deliberately review-only: no customer status changes,
        # no task, no draft and no automatic outgoing email.
        conn.execute(
            """UPDATE email_account_inbound_review
               SET status='linked_existing',linked_customer_id=?,
                   resolved_by_user_id=?,resolved_at=?,resolution_reason=?
               WHERE account_id=? AND stream=? AND folder=? AND uidvalidity=? AND uid=?""",
            (linked,actor_user_id,now,reason,account_id,stream,folder,uidvalidity,int(uid)),
        )
    else:
        conn.execute(
            """UPDATE email_account_inbound_review
               SET status='ignored',resolved_by_user_id=?,resolved_at=?,
                   resolution_reason=?
               WHERE account_id=? AND stream=? AND folder=? AND uidvalidity=? AND uid=?""",
            (actor_user_id,now,reason,account_id,stream,folder,uidvalidity,int(uid)),
        )
    conn.execute(
        """INSERT INTO email_account_inbound_review_actions(
           id,account_id,stream,folder,uidvalidity,uid,actor_user_id,
           action,target_user_id,customer_id,reason)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (uuid.uuid4().hex,account_id,stream,folder,uidvalidity,int(uid),
         actor_user_id,action,target,linked,reason),
    )
    return {"ok":True,"action":action,"account_id":account_id,
            "uid":int(uid),"target_user_id":target,"linked_customer_id":linked,
            "no_customer_mutation":True}
