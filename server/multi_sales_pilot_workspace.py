"""M6-16 scoped CRM workspace projections for independently signed pilot users.

Read-only across customers, contacts, tasks, quotes, events and outbox. Business
visibility always joins customers.owner_user_id to server verified actor; no
user-provided actor/role/owner query parameters. Never returns email bodies,
contact details from another owner, global secrets or transport handles.
"""
from __future__ import annotations

import sqlite3


class WorkspaceAccessError(ValueError):
    pass


def _active(conn,uid):
    row=conn.execute(
        """SELECT id,username,display_name,role FROM crm_users
           WHERE id=? AND status='active'""",(uid,),
    ).fetchone()
    if row is None:
        raise WorkspaceAccessError("active account required")
    return dict(row)


def _trusted_actor(conn,uid,external_actor):
    if external_actor is None:
        return _active(conn,uid)
    if (external_actor.get('id')!=uid or external_actor.get('role') not in ('sales','admin')
            or external_actor.get('status')!='active'):
        raise WorkspaceAccessError('Invalid cross-database actor binding')
    return dict(external_actor)


def overview(conn:sqlite3.Connection,uid:str,*,external_actor=None)->dict:
    user=_trusted_actor(conn,uid,external_actor)
    counts={}
    counts["customers"]=conn.execute(
        "SELECT COUNT(*) FROM customers WHERE owner_user_id=?",(uid,),
    ).fetchone()[0]
    for name,query in {
      "contacts":"""SELECT COUNT(*) FROM contacts x
          JOIN customers c ON c.id=x.customer_id WHERE c.owner_user_id=?""",
      "tasks":"""SELECT COUNT(*) FROM tasks x
          JOIN customers c ON c.id=x.customer_id
          WHERE c.owner_user_id=? AND x.status='open'
            AND (x.assigned_user_id IS NULL OR x.assigned_user_id=?)""",
      "quotes":"""SELECT COUNT(*) FROM quotes x
          JOIN customers c ON c.id=x.customer_id WHERE c.owner_user_id=?""",
      "events":"""SELECT COUNT(*) FROM events x
          JOIN customers c ON c.id=x.customer_id WHERE c.owner_user_id=?""",
      "email_drafts":"""SELECT COUNT(*) FROM email_outbox x
          JOIN customers c ON c.id=x.customer_id
          WHERE c.owner_user_id=?
            AND x.sales_owner_user_id=?
            AND x.mailbox_account_id IS NOT NULL
            AND x.status IN ('draft','awaiting_approval')""",
    }.items():
        bindings=(uid,uid) if name in {"tasks","email_drafts"} else (uid,)
        counts[name]=conn.execute(query,bindings).fetchone()[0]
    return {"ok":True,"user":user,"counts":counts,
            "mode":"scoped_readonly_workspace","trial":True,
            "permissions":{"read_own":True,"create_customer":False,
              "edit_customer":False,"approve_email":False,
              "send_email":False,"run_acquisition":False,"whatsapp":False}}


def collection(conn:sqlite3.Connection,uid:str,kind:str,*,limit:int=100,
               offset:int=0,external_actor=None)->dict:
    _trusted_actor(conn,uid,external_actor)
    limit=max(1,min(int(limit),100))
    offset=max(0,min(int(offset),10000))
    base={
      "customers":(
        """SELECT c.id,c.name,c.country,c.status,c.priority,c.owner_user_id,
                  c.updated_at
           FROM customers c WHERE c.owner_user_id=?""",(uid,), "c.name,c.id"),
      "contacts":(
        """SELECT x.id,x.customer_id,c.name AS customer_name,
                  x.name,x.role,x.email,x.email_status
           FROM contacts x JOIN customers c ON c.id=x.customer_id
           WHERE c.owner_user_id=?""",(uid,), "c.name,x.id"),
      "tasks":(
        """SELECT x.id,x.customer_id,c.name AS customer_name,x.action,
                  x.due_date,x.status,x.priority,x.processing_state
           FROM tasks x JOIN customers c ON c.id=x.customer_id
           WHERE c.owner_user_id=?
             AND (x.assigned_user_id IS NULL OR x.assigned_user_id=?)""",
        (uid,uid), "x.due_date DESC,x.id"),
      "quotes":(
        """SELECT x.id,x.customer_id,c.name AS customer_name,
                  x.product_code,x.product_name,x.price,x.currency,
                  x.incoterm,x.created_at
           FROM quotes x JOIN customers c ON c.id=x.customer_id
           WHERE c.owner_user_id=?""",(uid,), "x.created_at DESC,x.id"),
      "events":(
        """SELECT x.id,x.customer_id,c.name AS customer_name,
                  x.channel,x.direction,x.subject,x.summary,
                  x.occurred_at_bj
           FROM events x JOIN customers c ON c.id=x.customer_id
           WHERE c.owner_user_id=?""",(uid,), "x.occurred_at_bj DESC,x.id"),
      "outbox":(
        """SELECT x.id,x.customer_id,c.name AS customer_name,
                  x.subject,x.status,x.approval_status,x.send_at_beijing
           FROM email_outbox x JOIN customers c ON c.id=x.customer_id
           WHERE c.owner_user_id=? AND x.sales_owner_user_id=?
             AND x.mailbox_account_id IS NOT NULL""",
        (uid,uid), "x.created_at DESC,x.id"),
    }
    if kind not in base:
        raise WorkspaceAccessError("Unsupported scoped CRM module")
    statement,params,sort=base[kind]
    # This SQL string is a constant registered in source code, never a
    # caller-submitted projection/sort/table name.
    records=[dict(x) for x in conn.execute(
        statement+" ORDER BY "+sort+" LIMIT ? OFFSET ?",(*params,limit,offset))]
    count=conn.execute(
        "SELECT COUNT(*) FROM ("+statement+")",params).fetchone()[0]
    return {"ok":True,"module":kind,"scope":"mine","total":count,
            "limit":limit,"offset":offset,"items":records,
            "read_only":True}


def customer_detail(conn,uid,customer_id,*,external_actor=None):
    _trusted_actor(conn,uid,external_actor)
    record=conn.execute(
        """SELECT id,name,country,region,status,priority,customer_type,
                  owner_user_id,created_at,updated_at
           FROM customers WHERE id=? AND owner_user_id=?""",
        (customer_id,uid)).fetchone()
    if not record:
        return None
    # The nested objects are each constrained independently by customer_id
    # AND current owner. Never trust a raw customer_id from the browser.
    sub={}
    for table,sql in {
       "contacts":"""SELECT x.id,x.name,x.role,x.email,x.email_status
          FROM contacts x JOIN customers c ON c.id=x.customer_id
          WHERE x.customer_id=? AND c.owner_user_id=? ORDER BY x.id LIMIT 30""",
       "tasks":"""SELECT x.id,x.action,x.due_date,x.status
          FROM tasks x JOIN customers c ON c.id=x.customer_id
          WHERE x.customer_id=? AND c.owner_user_id=?
             AND (x.assigned_user_id IS NULL OR x.assigned_user_id=?)
          ORDER BY x.due_date DESC LIMIT 30""",
       "quotes":"""SELECT x.id,x.product_name,x.price,x.currency,x.created_at
          FROM quotes x JOIN customers c ON c.id=x.customer_id
          WHERE x.customer_id=? AND c.owner_user_id=?
          ORDER BY x.created_at DESC LIMIT 30""",
       "events":"""SELECT x.id,x.channel,x.subject,x.summary,x.occurred_at_bj
          FROM events x JOIN customers c ON c.id=x.customer_id
          WHERE x.customer_id=? AND c.owner_user_id=?
          ORDER BY x.occurred_at_bj DESC LIMIT 30""",
    }.items():
        params=(customer_id,uid,uid) if table=="tasks" else (customer_id,uid)
        sub[table]=[dict(x) for x in conn.execute(sql,params)]
    return {"ok":True,"customer":dict(record),"relations":sub,
            "read_only":True}
