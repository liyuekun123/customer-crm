"""Read-only website inquiry Today card for the current signed employee.

Website sync runs once per company. Its heartbeat is shared; inquiries,
attachment metadata and AI/draft counts are scoped to the employee's owned
customers. No website polling, schema mutation, SMTP or secrets here.
"""
from __future__ import annotations

import re

import multi_sales_original_views_m631 as VIEWS

_SCOPE="website_inquiry:lanjingchemical.com"
_TOKEN=re.compile(
    r"(?:^|\n)Website Attachment Token: [0-9a-f]{32}\.(?:pdf|docx|xlsx|txt)(?:\n|$)")
_LABEL=re.compile(r"(?:^|\n)Website Attachment: ([^\r\n]{1,180})(?:\n|$)")


def status(conn, user_id:str, *, runtime:dict|None=None) -> dict:
    VIEWS._verified(conn,user_id)
    status=dict(runtime or {})
    row=conn.execute(
        "SELECT last_sync_at,last_error,bootstrap_completed FROM "
        "website_inquiry_sync_state WHERE scope=?",(_SCOPE,)).fetchone()
    state={
        "last_sync_at":row[0] if row else None,
        # No internal credentials, paths or server errors in employee UI.
        "last_error":("最近同步出现异常，请管理员检查官网监控日志"
                      if row and row[1] else None),
        "bootstrap_completed":bool(row[2]) if row else False,
    }
    rows=conn.execute(
        """SELECT w.remote_message_id,w.company,w.customer_id,
                  w.status,w.remote_created_at,w.content,
                  a.status AS ai_status,o.status AS draft_status
           FROM website_inbound w
           JOIN customers c ON c.id=w.customer_id AND c.owner_user_id=?
           LEFT JOIN email_inbound i ON i.imap_folder='website-form'
             AND i.imap_uid=CAST(w.remote_message_id AS TEXT)
             AND i.customer_id=w.customer_id
           LEFT JOIN email_reply_analysis a ON a.inbound_id=i.id
           LEFT JOIN email_outbox o ON o.id=a.reply_outbox_id
             AND o.customer_id=w.customer_id
             AND o.sales_owner_user_id=?
             AND EXISTS (
               SELECT 1 FROM user_channel_bindings b
               WHERE b.user_id=? AND b.account_id=o.mailbox_account_id
                 AND b.active=1 AND b.permission='owner')
           ORDER BY w.remote_message_id DESC
           LIMIT 100""",(user_id,user_id,user_id)).fetchall()
    # The returned counts must not silently be a limit-100 approximation:
    # use independent full-count queries for every displayed metric.
    counts={
        r[0]:r[1] for r in conn.execute(
            """SELECT w.status,COUNT(*) FROM website_inbound w
               JOIN customers c ON c.id=w.customer_id
               WHERE c.owner_user_id=? GROUP BY w.status""",(user_id,))
    }
    pipeline={
        "ai_pending":conn.execute(
            """SELECT COUNT(*) FROM website_inbound w
               JOIN customers c ON c.id=w.customer_id AND c.owner_user_id=?
               JOIN email_inbound i ON i.imap_folder='website-form'
                 AND i.imap_uid=CAST(w.remote_message_id AS TEXT)
                 AND i.customer_id=w.customer_id AND i.ai_ignored_at IS NULL
               WHERE NOT EXISTS(
                 SELECT 1 FROM email_reply_analysis a WHERE a.inbound_id=i.id)""",
            (user_id,)).fetchone()[0],
        "awaiting_approval":conn.execute(
            """SELECT COUNT(DISTINCT o.id) FROM website_inbound w
               JOIN customers c ON c.id=w.customer_id AND c.owner_user_id=?
               JOIN email_inbound i ON i.imap_folder='website-form'
                 AND i.imap_uid=CAST(w.remote_message_id AS TEXT)
                 AND i.customer_id=w.customer_id
               JOIN email_reply_analysis a ON a.inbound_id=i.id
               JOIN email_outbox o ON o.id=a.reply_outbox_id
                 AND o.customer_id=w.customer_id
                 AND o.sales_owner_user_id=? AND o.status='awaiting_approval'
               WHERE EXISTS(
                 SELECT 1 FROM user_channel_bindings b
                 WHERE b.user_id=? AND b.account_id=o.mailbox_account_id
                   AND b.active=1 AND b.permission='owner')""",
            (user_id,user_id,user_id)).fetchone()[0]
    }
    recent=[]
    for r in rows[:8]:
        content=str(r[5] or "")
        match=_LABEL.search(content)
        recent.append({
            "remote_message_id":r[0],"company":r[1],
            "customer_id":r[2],"status":r[3],
            "remote_created_at":r[4],"ai_status":r[6],
            "draft_status":r[7],
            "has_attachment":bool(_TOKEN.search(content)),
            "attachment_name":(
                match.group(1).split(" (",1)[0][:120] if match
                else "Attachment" if _TOKEN.search(content) else None),
        })
    return {
        "ok":True,"scope":"employee_owned_website_inquiries",
        "can_trigger_sync":False,
        "company_id":"LANJING","website_domain":"lanjingchemical.com",
        "enabled":bool(status.get("enabled")),
        "thread_alive":bool(status.get("thread_alive")),
        "interval_seconds":max(60,int(status.get("interval_seconds") or 120)),
        "state":state,"counts":counts,"pipeline":pipeline,"recent":recent,
    }
