"""Company-wide customer business facts, strictly private communications.

Every employee can read customer/contact/quote business details regardless of
owner. Email events, mail approvals, inbox/outbox, and WA communication data
are NEVER company-shared: the verified employee's own channel provenance must
match. Legacy unbound mail belongs only to the original Alex account.
"""
from __future__ import annotations
import sqlite3
from crm_business_repository import ASCII_SORT, BusinessRepository
import database_access as DB_ACCESS
import email_engagement_service as ENG
import multi_sales_pilot_workspace as OLD
import multi_sales_private_channels as PRIVATE

MODULES=frozenset(("customers","contacts","tasks","quotes","events","outbox"))


def verified_user(conn:sqlite3.Connection,uid:str,external_actor=None)->dict:
    return OLD._trusted_actor(conn,uid,external_actor)


def overview(conn:sqlite3.Connection,uid:str,*,external_actor=None)->dict:
    person=verified_user(conn,uid,external_actor)
    scalar=lambda sql,args=():conn.execute(sql,args).fetchone()[0]
    events_pred,events_args=PRIVATE.event_row(conn,uid,"x")
    drafts_pred,drafts_args=PRIVATE.email_row(conn,uid,"x","email_outbox")
    counts={
      "customers":scalar("SELECT COUNT(*) FROM customers"),
      "owned_customers":scalar("SELECT COUNT(*) FROM customers WHERE owner_user_id=?",(uid,)),
      "contacts":scalar("SELECT COUNT(*) FROM contacts x JOIN customers c ON c.id=x.customer_id"),
      "tasks":scalar("SELECT COUNT(*) FROM tasks x JOIN customers c ON c.id=x.customer_id WHERE x.status='open'"),
      "my_tasks":scalar("""SELECT COUNT(*) FROM tasks x JOIN customers c ON c.id=x.customer_id
                         WHERE x.status='open' AND
                         (x.assigned_user_id=? OR (x.assigned_user_id IS NULL AND c.owner_user_id=?))""",
                        (uid,uid)),
      "quotes":scalar("SELECT COUNT(*) FROM quotes x JOIN customers c ON c.id=x.customer_id"),
      "events":scalar("SELECT COUNT(*) FROM events x JOIN customers c ON c.id=x.customer_id WHERE "+events_pred,events_args),
      "email_drafts":scalar("SELECT COUNT(*) FROM email_outbox x WHERE "+drafts_pred+
         " AND x.status IN ('draft','awaiting_approval')",drafts_args),
    }
    return {"ok":True,"user":person,"counts":counts,
      "mode":"company_shared_customer_readonly",
      "read_scope":"all_customers_private_employee_messages","trial":False,
      "permissions":{"read_company_customers":True,"read_company_history":True,
        "read_other_employee_mail":False,"read_other_employee_whatsapp":False,
        "read_private_mailbox_credentials":False,
        "create_customer":False,"edit_customer":False,
        "transfer_customer":False,"approve_email":False,
        "send_email":False,"run_acquisition":False,"whatsapp":False}}


# All fields are explicitly enumerated, never supplied by HTTP query strings.
PROJECTIONS={
 "customers":(
   """SELECT c.id,c.name,c.country,c.region,c.domain,c.customer_type,c.status,c.priority,
      c.excluded,c.exclude_reason,c.owner_user_id,
      COALESCE(u.display_name,'未分配') AS owner_name,c.updated_at
      FROM customers c LEFT JOIN crm_users u ON u.id=c.owner_user_id""",
   "c.name COLLATE NOCASE,c.id"),
 "contacts":(
   """SELECT x.id,x.customer_id,c.name AS customer_name,x.name,x.role,
      x.email,x.phone,x.whatsapp,x.email_status,c.owner_user_id,
      COALESCE(u.display_name,'未分配') AS owner_name
      FROM contacts x JOIN customers c ON c.id=x.customer_id
      LEFT JOIN crm_users u ON u.id=c.owner_user_id""",
   "c.name COLLATE NOCASE,x.id"),
 "tasks":(
   """SELECT x.id,x.customer_id,c.name AS customer_name,x.action,x.note,
      x.due_date,x.status,x.priority,x.assigned_user_id,c.owner_user_id,
      COALESCE(u.display_name,'未分配') AS owner_name
      FROM tasks x JOIN customers c ON c.id=x.customer_id
      LEFT JOIN crm_users u ON u.id=c.owner_user_id""",
   "x.due_date DESC,x.id"),
 "quotes":(
   """SELECT x.id,x.customer_id,c.name AS customer_name,x.product_code,x.product_name,
      x.price,x.currency,x.incoterm,x.qty,x.term,x.created_at,c.owner_user_id,
      COALESCE(u.display_name,'未分配') AS owner_name
      FROM quotes x JOIN customers c ON c.id=x.customer_id
      LEFT JOIN crm_users u ON u.id=c.owner_user_id""",
   "x.created_at DESC,x.id"),
 "events":(
   """SELECT x.id,x.customer_id,c.name AS customer_name,x.channel,x.direction,
      x.subject,x.summary,x.occurred_at_bj,c.owner_user_id,
      COALESCE(u.display_name,'未分配') AS owner_name
      FROM events x JOIN customers c ON c.id=x.customer_id
      LEFT JOIN crm_users u ON u.id=c.owner_user_id""",
   "x.occurred_at_bj DESC,x.id"),
 "outbox":(
   """SELECT x.id,x.customer_id,c.name AS customer_name,x.subject,x.status,
      x.approval_status,x.send_at_beijing,c.owner_user_id,
      COALESCE(u.display_name,'未分配') AS owner_name
      FROM email_outbox x JOIN customers c ON c.id=x.customer_id
      LEFT JOIN crm_users u ON u.id=c.owner_user_id""",
   "x.created_at DESC,x.id"),
}


def collection(conn:sqlite3.Connection,uid:str,module:str,*,limit:int=100,
               offset:int=0,external_actor=None)->dict:
    verified_user(conn,uid,external_actor)
    if module not in MODULES:
        raise OLD.WorkspaceAccessError("Unsupported shared customer module")
    limit=max(1,min(int(limit),100));offset=max(0,min(int(offset),100000))
    statement,sorting=PROJECTIONS[module]
    if module=="events":
        condition,args=PRIVATE.event_row(conn,uid,"x")
        statement+=" WHERE "+condition
    elif module=="outbox":
        condition,args=PRIVATE.email_row(conn,uid,"x","email_outbox")
        statement+=" WHERE "+condition
    else:args=[]
    items=[dict(x) for x in conn.execute(
        statement+" ORDER BY "+DB_ACCESS.sql_for(
            conn,
            sqlite=sorting,
            pg=sorting.replace("c.name COLLATE NOCASE", ASCII_SORT),
        )+" LIMIT ? OFFSET ?",(*args,limit,offset))]
    total=conn.execute("SELECT COUNT(*) FROM ("+statement+")",args).fetchone()[0]
    return {"ok":True,"module":module,
            "scope":"employee_private_mail" if module in {"events","outbox"} else "company_shared",
            "total":total,"limit":limit,"offset":offset,"items":items,
            "read_only":True}


def directory(conn:sqlite3.Connection,uid:str,*,limit:int=100,
              offset:int=0,external_actor=None)->dict:
    verified_user(conn,uid,external_actor)
    limit=max(1,min(int(limit),100));offset=max(0,min(int(offset),100000))
    items,total=BusinessRepository(conn,dialect=DB_ACCESS.db_dialect(conn)).directory(limit,offset)
    return {"ok":True,"scope":"company_directory",
            "total":total,"items":items,"limit":limit,"offset":offset,
            "read_only":True}


def directory_in_tx(store,uid,*,limit=100,offset=0):
    store.actor(uid)
    limit=max(1,min(int(limit),100));offset=max(0,min(int(offset),100000))
    items,total=store.directory(limit,offset)
    return {"ok":True,"scope":"company_directory","total":total,"items":items,
            "limit":limit,"offset":offset,"read_only":True}


def customer_detail(conn:sqlite3.Connection,uid:str,customer_id:str,*,
                    external_actor=None)->dict|None:
    verified_user(conn,uid,external_actor)
    sql="""SELECT c.id,c.name,c.country,c.region,c.domain,c.aliases,c.group_name,
         c.customer_type,c.status,c.priority,c.score,c.notes,c.profile_md,
         c.tz,c.source_primary,c.source_ref,c.merged_into,
         c.relationship_state,c.relationship_reason,c.excluded,c.exclude_reason,
         c.stop_reason,c.stop_note,
         c.owner_user_id,COALESCE(u.display_name,'未分配') AS owner_name,
         c.assignment_source,c.assigned_at,c.created_at,c.updated_at
         FROM customers c LEFT JOIN crm_users u ON u.id=c.owner_user_id
         WHERE c.id=?"""
    customer=conn.execute(sql,(customer_id,)).fetchone()
    if customer is None:return None
    nested={
     "contacts":"""SELECT id,name,role,email,phone,whatsapp,email_status,
                    verify_result,notes,level,is_primary,is_fallback,
                    is_do_not_send FROM contacts
                    WHERE customer_id=? ORDER BY id LIMIT 100""",
     "tasks":"""SELECT id,action,note,due_date,status,priority,
                 assigned_user_id FROM tasks
                 WHERE customer_id=? ORDER BY due_date DESC,id LIMIT 100""",
     "quotes":"""SELECT id,product_code,product_name,price,currency,term,
                 incoterm,qty,note,created_at FROM quotes
                 WHERE customer_id=? ORDER BY created_at DESC,id LIMIT 100""",
    }
    related={key:[dict(row) for row in conn.execute(q,(customer_id,))]
             for key,q in nested.items()}
    import quickemailverification_service as QEV
    related["contacts"]=QEV.enrich_contact_verifications(
        conn,related["contacts"])
    import lanjing_qev_contact_recovery as RECOVERY
    # A shared company-directory permission does NOT permit viewing another
    # employee's private email ID or its draft-replacement workflow.
    related["contact_recovery_jobs"]=(
        RECOVERY.customer_snapshot(conn,customer_id)
        if customer["owner_user_id"]==uid else [])
    import lanjing_manual_buyer_research as BUYER_RESEARCH
    related["manual_buyer_research"]=(
        BUYER_RESEARCH.snapshot(conn,customer_id)
        if customer["owner_user_id"]==uid else None)
    # A task's note can contain a private buyer reply, drafting instruction,
    # WhatsApp number or a mail transport result. Customer ownership and
    # the colleague's task assignment are NOT email/WA access evidence.
    # Display only this employee's strictly manual non-outbound tasks.
    related["tasks"]=[dict(row) for row in conn.execute("""
         SELECT id,action,note,due_date,status,priority,assigned_user_id,
                kind,is_send,worker_state,opportunity_id
         FROM tasks WHERE customer_id=?
           AND (assigned_user_id=? OR (assigned_user_id IS NULL
                AND EXISTS(SELECT 1 FROM customers c WHERE c.id=tasks.customer_id
                           AND c.owner_user_id=?)))
           AND COALESCE(is_send,0)=0 AND outbound_account_id IS NULL
           AND COALESCE(worker_state,'manual_only')='manual_only'
         ORDER BY due_date DESC,id LIMIT 100""",(customer_id,uid,uid))]
    events_where,events_args=PRIVATE.event_row(conn,uid,"e")
    related["events"]=[dict(r) for r in conn.execute(
        """SELECT e.id,e.contact_id,e.channel,e.direction,e.event_type,e.source,e.subject,
            e.summary,e.body,e.batch,e.intent,e.outcome,e.attachments,
            e.occurred_at_bj,e.occurred_at_local,e.created_at,e.related_products,
            ct.name AS contact_name,ct.email AS contact_email
            FROM events e LEFT JOIN contacts ct ON ct.id=e.contact_id AND ct.customer_id=e.customer_id
            WHERE e.customer_id=? AND """+events_where+
        " ORDER BY e.occurred_at_bj DESC,e.id LIMIT 100",(customer_id,*events_args))]
    outbox_where,outbox_args=PRIVATE.email_row(conn,uid,"x","email_outbox")
    related["outbox"]=[dict(r) for r in conn.execute(
        """SELECT x.id,x.subject,x.status,x.approval_status,x.send_at_beijing,
            x.sent_at FROM email_outbox x WHERE x.customer_id=? AND """+outbox_where+
        " ORDER BY x.created_at DESC,x.id LIMIT 100",(customer_id,*outbox_args))]
    related["engagement"] = ENG.customer_signals(conn, customer_id, actor=uid)
    return {"ok":True,"customer":dict(customer),"relations":related,
            "scope":"company_shared_customer_private_messages","read_only":True,
            "can_edit":False,"can_approve":False,"can_send":False}
