"""Company customer-linked archived email correspondence is team visible.

Read-only timeline records are separate from personal mail inbox, pending drafts,
approvals, account passwords and dispatch rights.
"""
from __future__ import annotations
import sqlite3
import multi_sales_company_shared_read as SHARED

def correspondence(conn:sqlite3.Connection,viewer_id:str,customer_id:str,
                   *,limit:int=400)->list[dict]:
    SHARED.verified_user(conn,viewer_id)
    if not conn.execute("SELECT id FROM customers WHERE id=?",(customer_id,)).fetchone():
        return []
    rows=conn.execute("""
        SELECT e.id,e.customer_id,e.contact_id,e.channel,e.direction,e.event_type,
            e.batch,e.intent,e.occurred_at_bj,e.occurred_at_local,e.tz,
            e.subject,e.body,e.summary,e.attachments,e.related_products,e.outcome,
            e.source,e.message_id,
            ct.name AS contact_name,ct.email AS contact_email,ct.role AS contact_role,
            a.sales_owner_user_id,owner.display_name AS sales_owner_name,
            a.actor_user_id,actor.display_name AS actor_name,
            a.channel_account_id,account.address_normalized AS account_address,
            a.execution_actor,a.attribution_method,
            (SELECT o.to_addr FROM email_outbox o
                WHERE o.crm_event_id=e.id AND o.customer_id=e.customer_id
                  AND o.status IN ('sent','sent_archive_failed')
                ORDER BY o.id LIMIT 1) AS mail_to,
            (SELECT o.cc FROM email_outbox o
                WHERE o.crm_event_id=e.id AND o.customer_id=e.customer_id
                  AND o.status IN ('sent','sent_archive_failed')
                ORDER BY o.id LIMIT 1) AS mail_cc,
            (SELECT i.from_addr FROM email_inbound i
                WHERE i.event_id=e.id AND i.customer_id=e.customer_id
                  AND i.match_status='applied'
                ORDER BY i.id LIMIT 1) AS mail_from
        FROM events e
        LEFT JOIN contacts ct ON ct.id=e.contact_id AND ct.customer_id=e.customer_id
        LEFT JOIN activity_attribution a ON a.event_id=e.id
        LEFT JOIN crm_users owner ON owner.id=a.sales_owner_user_id
        LEFT JOIN crm_users actor ON actor.id=a.actor_user_id
        LEFT JOIN channel_accounts account ON account.id=a.channel_account_id
             AND account.company_id='LANJING' AND account.channel='email'
        WHERE e.customer_id=? AND e.channel='email' AND (
           (e.direction='out' AND EXISTS (
               SELECT 1 FROM email_outbox o WHERE o.crm_event_id=e.id
               AND o.customer_id=e.customer_id
               AND o.status IN ('sent','sent_archive_failed')))
           OR (e.direction='in' AND (
               EXISTS (SELECT 1 FROM email_inbound i WHERE i.event_id=e.id
                   AND i.customer_id=e.customer_id AND i.match_status='applied')
               OR (e.source IN ('Email MCP IMAP回复同步','Email MCP IMAP退信同步')
                   AND e.event_type IN ('客户回复','退信'))))
        )
        ORDER BY (e.occurred_at_bj IS NULL),e.occurred_at_bj,e.id LIMIT ?""",
        (customer_id,max(1,min(limit,500)))).fetchall()
    result=[]
    for row in rows:
        item=dict(row)
        item["shared_email_readonly"]=True
        item["correspondence_scope"]="customer_timeline_only"
        if item["direction"]=="out":
            item["mail_from"]=item["account_address"]
        else:
            item["mail_to"]=item["account_address"]
        result.append(item)
    return result

def shared_timeline(conn:sqlite3.Connection,viewer_id:str,customer_id:str,
                    private_events:list[dict])->list[dict]:
    verified=correspondence(conn,viewer_id,customer_id)
    non_email=[dict(e) for e in private_events if e.get("channel")!="email"]
    return sorted([*non_email,*verified],
        key=lambda e:(e.get("occurred_at_bj") or "",str(e.get("id") or "")))
