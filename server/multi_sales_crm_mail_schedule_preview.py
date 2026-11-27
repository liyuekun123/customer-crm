"""Read-only authenticated CRM approval schedule preview for staff UI.

This is deliberately NOT a sender. It reports candidate counts and reasons,
without recipient addresses, mail content or any queue mutation.
"""
from __future__ import annotations
import sqlite3
from datetime import datetime
from multi_sales_crm_scheduler_adapter import due_in_beijing

def preview(conn:sqlite3.Connection,*,actor:str,account_id:str,now:datetime|None=None):
    if not actor or not account_id:raise ValueError("Authenticated owner and account required")
    owned=conn.execute("""SELECT 1 FROM user_channel_bindings b
        JOIN channel_accounts a ON a.id=b.account_id
        JOIN crm_users u ON u.id=b.user_id
        WHERE b.account_id=? AND b.user_id=? AND b.active=1
          AND b.permission='owner' AND a.company_id='LANJING'
          AND a.channel='email' AND u.status='active' LIMIT 1""",
        (account_id,actor)).fetchone()
    if not owned:raise PermissionError("Not the mailbox owner")
    rows=conn.execute("""SELECT e.status,e.approval_status,e.send_at_beijing,
        e.approved_content_hash,e.content_hash,h.state,h.remote_msgid,
        h.approved_content_hash,h.send_at_beijing
        FROM email_outbox e
        LEFT JOIN personal_email_handoff_intents h ON h.email_id=e.id
        WHERE e.mailbox_account_id=? AND e.sales_owner_user_id=?
          AND e.status IN ('approved','scheduled','sending','delivery_unconfirmed')
        ORDER BY e.id""",(account_id,actor)).fetchall()
    result={"account_id":account_id,"candidate_count":len(rows),
        "due_candidates":0,"future_candidates":0,
        "blocked_or_unverified":0,"uncertain_delivery":0,
        "ready_to_send":False,"smtp_enabled":False}
    for r in rows:
        status,approval,when,approved_hash,content_hash,intent,remote,intent_hash,intent_when=r
        if status in ("sending","delivery_unconfirmed"):
            result["uncertain_delivery"]+=1
        elif (status not in ("approved","scheduled") or approval!="approved"
              or not approved_hash or approved_hash!=content_hash
              or intent!="in_flight" or remote
              or intent_hash!=approved_hash or intent_when!=when):
            result["blocked_or_unverified"]+=1
        elif due_in_beijing(when,now=now):
            result["due_candidates"]+=1
        else:result["future_candidates"]+=1
    return result
