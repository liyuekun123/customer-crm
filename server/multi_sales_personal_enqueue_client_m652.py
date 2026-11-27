"""4180->4193 one signed Iris enqueue request; never routes through 4192."""
from __future__ import annotations

import sqlite3
import httpx
import multi_sales_personal_enqueue_m652 as SIGNED
import multi_sales_mailbox as MAIL

class PrivateEnqueueError(ValueError):pass

def post(conn:sqlite3.Connection,actor:str,email_id:str,request:dict,
         *,transport=None,key:bytes|None=None):
    row=conn.execute("""SELECT e.sales_owner_user_id,e.mailbox_account_id,
           e.approved_content_hash,e.send_at_beijing,h.state,
           h.sales_owner_user_id AS intent_owner,
           h.mailbox_account_id AS intent_mailbox,
           h.approved_content_hash AS intent_hash,
           h.send_at_beijing AS intent_time,h.remote_msgid
         FROM email_outbox e JOIN personal_email_handoff_intents h ON h.email_id=e.id
         WHERE e.id=? AND e.sales_owner_user_id=?""",(email_id,actor)).fetchone()
    if not row:
        raise PrivateEnqueueError("No current employee email and intent")
    r=dict(row)
    if (r["state"]!="in_flight" or r["remote_msgid"]
        or r["intent_owner"]!=actor or r["intent_mailbox"]!=r["mailbox_account_id"]
        or r["approved_content_hash"]!=r["intent_hash"]
        or r["send_at_beijing"]!=r["intent_time"]):
        raise PrivateEnqueueError("Immutable local handoff is not current")
    try:
        mailbox=MAIL.bound_mailbox(conn,actor,r["mailbox_account_id"],for_send=True)
    except MAIL.MailboxIdentityError as exc:
        raise PrivateEnqueueError("No live Iris outbound mailbox grant") from exc
    if (mailbox["address_normalized"]!=SIGNED.IRIS or
        mailbox.get("endpoint")!="http://127.0.0.1:4193"):
        raise PrivateEnqueueError("Personal mail may never use Alex bridge")
    data=SIGNED.envelope(email_id,r["intent_hash"],r["intent_time"],request)
    body=SIGNED.canonical(data)
    try:
        head=SIGNED.signed_headers(email_id,actor,body,key=key)
    except SIGNED.EnqueueAuthError as exc:
        raise PrivateEnqueueError("Private enqueue credential not available") from exc
    try:
        with httpx.Client(timeout=9,transport=transport,trust_env=False) as client:
            health=client.get("http://127.0.0.1:4193/health")
            info=health.json()
            if (health.status_code!=200 or info.get("ok") is not True
                or info.get("company_id")!="LANJING" or info.get("mailbox_id")!=SIGNED.IRIS
                or info.get("account_isolated") is not True
                or info.get("read_only") is not False
                or info.get("outbound_enabled") is not True):
                raise PrivateEnqueueError("4193 identity or outbound commissioning missing")
            response=client.post("http://127.0.0.1:4193"+SIGNED.target(email_id),
                                 content=body,
                                 headers={**head,"Content-Type":"application/json"})
            reply=response.json()
    except (httpx.HTTPError,ValueError) as exc:
        if isinstance(exc,PrivateEnqueueError):raise
        # The remote may have committed before the response was lost.
        return {"ok":False,"status":"needs_reconcile","safe_to_auto_retry":False}
    if (response.status_code!=200 or reply.get("ok") is not True
        or reply.get("external_id")!=email_id
        or reply.get("request_hash")!=r["intent_hash"]
        or reply.get("send_at_beijing")!=r["intent_time"]
        or reply.get("status")!="scheduled" or not reply.get("msgid")):
        return {"ok":False,"status":"needs_reconcile","safe_to_auto_retry":False}
    # This HTTP ACK is not authoritative. Caller must GET signed receipt.
    return {"ok":True,"status":"ack_only","msgid":reply["msgid"],
            "safe_to_auto_retry":False}
