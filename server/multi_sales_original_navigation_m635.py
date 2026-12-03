"""Original Alex CRM board and search JSON, scoped to the active employee.

This is NOT another frontend. The original web/app.js invokes these exact
routes and renders the same board/search DOM for Alex and Iris. Business
directory is shared, communication event details are mailbox-private.
"""
from __future__ import annotations

from html import escape
import sqlite3

from crm_business_repository import ASCII_SORT
import database_access as DB_ACCESS
import multi_sales_company_shared_read as COMPANY
import multi_sales_private_channels as PRIVATE


def board(conn:sqlite3.Connection,uid:str,*,excluded:str="0",limit_per_col:int=40):
    COMPANY.verified_user(conn,uid)
    if excluded not in {"0","1","all"}:
        raise ValueError("Invalid customer exclusion filter")
    limit=max(1,min(int(limit_per_col),60))
    predicate="1=1" if excluded=="all" else "c.excluded=?"
    params=[] if excluded=="all" else [int(excluded)]
    statuses=[dict(x) for x in conn.execute(
        "SELECT COALESCE(NULLIF(c.status,''),'未分类') AS status,COUNT(*) AS n "
        "FROM customers c WHERE "+predicate+
        " GROUP BY COALESCE(NULLIF(c.status,''),'未分类') ORDER BY n DESC,status",
        params)]
    columns=[]
    for status in statuses:
        rows=[dict(r) for r in conn.execute(
            """SELECT c.id,c.name,c.country,
            c.priority FROM customers c WHERE """+predicate+
            " AND COALESCE(NULLIF(c.status,''),'未分类')=? "
            +DB_ACCESS.sql_for(
                conn,
                sqlite="ORDER BY c.priority ASC,c.name COLLATE NOCASE LIMIT ?",
                pg="ORDER BY c.priority ASC,"+ASCII_SORT+" LIMIT ?",
            ),
            [*params,status["status"],limit])]
        for r in rows:
            r.update(days_since_last=None,need_followup=False)
        columns.append({"status":status["status"],"stage":status["status"],
                        "n":status["n"],"items":rows})
    # Commercial activity may be shared through a separate audited owner-aware
    # projection. Do not fake customer interest from other salespeople's email.
    return {"columns":columns,"commercial_progress":{"categories":[]},
            "company_shared":True,"communication_metrics":"not_inferred"}


def search(conn:sqlite3.Connection,uid:str,*,q:str="",limit:int=60):
    COMPANY.verified_user(conn,uid)
    if len(q)>120:raise ValueError("Search query too long")
    query=q.strip()
    if not query:return {"q":q,"total":0,"items":[]}
    limit=max(1,min(int(limit),60))
    scoped,args=PRIVATE.event_row(conn,uid,"e")
    like="%"+query.replace("%","\\%").replace("_","\\_")+"%"
    values=[*args,*([like]*4),limit]
    rows=conn.execute("""SELECT e.id,e.customer_id,c.name AS customer_name,
        c.country,e.event_type,e.channel,e.direction,e.occurred_at_bj,
        e.subject,e.summary,e.body
        FROM events e JOIN customers c ON c.id=e.customer_id
        WHERE """+scoped+""" AND (c.name LIKE ? ESCAPE '\\'
        OR e.subject LIKE ? ESCAPE '\\' OR e.summary LIKE ? ESCAPE '\\'
        OR e.body LIKE ? ESCAPE '\\')
        ORDER BY e.occurred_at_bj DESC,e.id DESC LIMIT ?""",values).fetchall()
    items=[]
    for row in rows:
        data=dict(row)
        # Original app.js inserts `snip` into innerHTML after highlight marker
        # replacement. Escape customer-provided text *at the server boundary*.
        raw=(data.get("summary") or data.get("body") or "")[:280]
        data["snip"]=escape(raw,quote=True)
        data.pop("body",None)
        data.pop("summary",None)
        items.append(data)
    return {"q":q,"total":len(items),"items":items,
            "scope":"employee_mailbox_only_for_private_events"}
