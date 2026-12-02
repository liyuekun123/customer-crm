"""Original Tools tabs' EXACT /api contracts over employee-scoped CRM rows.

No second frontend or operational shortcuts. Buttons for uncommissioned
mailbox sync and worker generation must not be enabled for Iris.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3

import multi_sales_original_views_m631 as VIEWS
import multi_sales_private_channels as PRIVATE
import queries as Q
import email_ai_sync as AI_SYNC
import email_followup_sync as FOLLOWUP_SYNC
import email_followup_service as FOLLOWUP_SERVICE
import email_ai_provider as AI_PROVIDER
import multi_sales_inbound_review as INBOUND_REVIEW
import customer_intake as INTAKE


def dossier(conn:sqlite3.Connection,uid:str,product:str="",file_type:str=""):
    VIEWS._verified(conn,uid)
    where,params=PRIVATE.event_row(conn,uid,"e")
    events=conn.execute("""SELECT e.id,e.customer_id,c.name customer_name,
        e.occurred_at_bj,e.direction,e.attachments,e.related_products
        FROM events e JOIN customers c ON c.id=e.customer_id
        WHERE """+where+" AND e.attachments IS NOT NULL AND e.attachments<>'' "
        "ORDER BY e.occurred_at_bj DESC,e.id DESC LIMIT 800",params).fetchall()
    rows=[];events_with_files=0
    for ev in events:
        try:files=json.loads(ev["attachments"] or "[]")
        except (ValueError,TypeError):continue
        if not isinstance(files,list) or not files:continue
        try:products=json.loads(ev["related_products"] or "[]")
        except (ValueError,TypeError):products=[]
        if not isinstance(products,list):products=[]
        events_with_files+=1
        for item in files[:25]:
            name=item.get("filename") or item.get("name") if isinstance(item,dict) else str(item)
            name=str(name or "").rsplit("/",1)[-1].rsplit("\\",1)[-1]
            if file_type and file_type.casefold() not in name.casefold():continue
            if product and not any(product.casefold() in str(p).casefold() for p in products):continue
            rows.append({"customer_id":ev["customer_id"],"customer_name":ev["customer_name"],
                "occurred_at_bj":ev["occurred_at_bj"],"direction":ev["direction"],
                "file":name,"products":[str(p) for p in products][:20]})
    return {"items":rows[:200],"total":len(rows),"events_with_files":events_with_files,
            "scope":"company_events_plus_personal_mailbox_only"}


def gaps(conn,uid,field=""):
    VIEWS._verified(conn,uid)
    if field and field not in {"country","domain","region","priority","status",
                               "customer_type","tz","size_match","score"}:
        raise ValueError("Field not eligible for gap diagnostics")
    result=Q.gaps(conn,field=field,limit=300)
    result["bulk_enabled"]=False
    return result


def imports(conn,uid,limit=100):
    VIEWS._verified(conn,uid)
    rows=[dict(r) for r in conn.execute("""SELECT id,source_file,imported_at,
        rows_read,rows_created,rows_merged,rows_skipped,notes
        FROM imports ORDER BY imported_at DESC,id DESC LIMIT ?""",
        (max(1,min(int(limit),100)),))]
    return {"items":rows,"total":len(rows),"scope":"company_shared_import_audit"}


def duplicates(conn,uid,min_score:float=0.72):
    VIEWS._verified(conn,uid)
    if not 0.5<=min_score<=1.0:raise ValueError("Invalid duplicate threshold")
    items=Q.dup_candidates(conn,min_score=min_score)
    import database_access as DB_ACCESS
    if DB_ACCESS.table_exists(conn,"dup_dismissed"):
        dismissed={tuple(row) for row in conn.execute("SELECT a,b FROM dup_dismissed")}
        dismissed|={(b,a) for a,b in dismissed}
        items=[r for r in items if (r["a"]["id"],r["b"]["id"]) not in dismissed]
    return {"total":len(items),"items":items,"company_shared":True,
            "merge_enabled":False}


def products_check(conn,uid,codes:str=""):
    VIEWS._verified(conn,uid)
    if len(codes)>1200:raise ValueError("Too many grade codes")
    want=[x.strip() for x in re.split(r"[,，;；\s]+",codes) if x.strip()][:40]
    known=[];unknown=[]
    for candidate in want:
        upper=candidate.upper()
        row=conn.execute("""SELECT code,name,category,cas,aliases FROM products
            WHERE UPPER(code)=? OR UPPER(COALESCE(aliases,'')) LIKE ?
            OR UPPER(code) LIKE ? OR UPPER(COALESCE(aliases,'')) LIKE ?
            ORDER BY (UPPER(code)=?) DESC LIMIT 1""",
            (upper,"%"+upper+"%","%"+upper+"%","%"+upper+"%",upper)).fetchone()
        if row:known.append({**dict(row),"input":candidate})
        else:unknown.append({"input":candidate,
            "hint":"该牌号没有对应产品主数据，实际可供货仍需核实"})
    return {"ok":not unknown,"known":known,"unknown":unknown,
            "total_in_catalog":conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]}


def _stream_readiness(conn,uid,stream):
    """Read-only status for this employee's explicitly commissioned mailbox stream."""
    account_ids=PRIVATE.account_ids(conn,uid)
    allow={x.strip() for x in os.environ.get(
        "CRM_MULTI_INBOUND_ACCOUNT_IDS","").split(",") if x.strip()}
    streams={x.strip() for x in os.environ.get(
        "CRM_MULTI_INBOUND_STREAMS","replies,bounces").split(",") if x.strip()}
    commissioned=(os.environ.get("CRM_MULTI_USER_AUTH")=="0"
        and os.environ.get("CRM_NATIVE_EMPLOYEE_ROUTING")=="1"
        and os.environ.get("CRM_ACTIVE_COMPANY")=="LANJING"
        and os.environ.get("CRM_MULTI_INBOUND_APPLY_ENABLED")=="1"
        and os.environ.get("CRM_MULTI_INBOUND_WORKER_ENABLED")=="1")
    active=[x for x in account_ids if x in allow] if commissioned and stream in streams else []
    pending=0
    non_target_retained=0
    if account_ids:
        marks=",".join("?" for _ in account_ids)
        review_rows=conn.execute("""SELECT account_id,stream,evidence_json
            FROM email_account_inbound_review
            WHERE status='needs_review' AND stream=? AND account_id IN ("""+marks+")",
            (stream,*account_ids)).fetchall()
        for review in review_rows:
            try:evidence=json.loads(review["evidence_json"] or "{}")
            except (TypeError,ValueError):evidence={}
            if INBOUND_REVIEW.is_non_target_evidence(
                    conn,review["account_id"],stream,evidence):
                non_target_retained+=1
            else:
                pending+=1
    states=[]
    for account_id in active:
        cursor=conn.execute("""SELECT * FROM email_account_sync_cursors
            WHERE account_id=? AND stream=? AND folder='INBOX'""",
            (account_id,stream)).fetchone()
        run=conn.execute("""SELECT status,finished_at,error_code FROM
            email_account_sync_runs WHERE account_id=? AND stream=?
            ORDER BY finished_at DESC,id DESC LIMIT 1""",
            (account_id,stream)).fetchone()
        states.append({
            "account_id":account_id,
            **(dict(cursor) if cursor else {}),
            "last_sync_at":run["finished_at"] if run else None,
            "last_status":run["status"] if run else None,
            "last_error":run["error_code"] if run else None,
        })
    return {
        "enabled":bool(active),
        "folder":"INBOX",
        "interval_seconds":max(30,min(900,int(os.environ.get(
            "CRM_MULTI_INBOUND_POLL_SECONDS","90")))),
        "state":states[0] if len(states)==1 else ({"accounts":states} if states else {}),
        "pending_inbound_review":pending,
        "non_target_retained_for_audit":non_target_retained,
        "sync_available":False,
        "scope":"signed_employee_mailbox_only",
    }


def bounce_status(conn,uid):
    VIEWS._verified(conn,uid)
    where,args=PRIVATE.email_row(conn,uid,"b","email_bounces")
    rows=[dict(r) for r in conn.execute("""SELECT b.id,b.recipient,b.bounced_at,
       b.status_code,b.diagnostic,b.customer_id,b.match_status,b.created_at,
       c.name AS customer_name,k.name AS fallback_name,k.email AS fallback_email
       FROM email_bounces b LEFT JOIN customers c ON c.id=b.customer_id
       LEFT JOIN contacts k ON k.id=b.fallback_contact_id
       WHERE """+where+" ORDER BY b.created_at DESC LIMIT 100",args)]
    counts={key:sum(1 for r in rows if r["match_status"]==key)
            for key in ("applied","contact_only","unmatched","ambiguous")}
    return {**_stream_readiness(conn,uid,"bounces"),"counts":counts,
            "recent":rows,"total":len(rows)}


def reply_status(conn,uid):
    VIEWS._verified(conn,uid)
    where,args=PRIVATE.email_row(conn,uid,"i","email_inbound")
    rows=[dict(r) for r in conn.execute("""SELECT i.id,i.customer_id,i.from_name,
       i.from_addr,i.subject,i.body_text,i.received_at_bj,i.kind,i.match_status,
       i.match_method,i.created_at,i.attachments_json,c.name AS customer_name
       FROM email_inbound i LEFT JOIN customers c ON c.id=i.customer_id
       WHERE """+where+" ORDER BY i.received_at_bj DESC,i.id DESC LIMIT 100",args)]
    for r in rows:
        try:r["attachments"]=json.loads(r.pop("attachments_json") or "[]")
        except (ValueError,TypeError):r["attachments"]=[]
    counts={key:sum(1 for r in rows if r["match_status"]==key)
            for key in ("applied","unmatched","mailbox_only","ambiguous")}
    return {**_stream_readiness(conn,uid,"replies"),
            "counts":counts,"recent":rows,"total":len(rows)}


def followup_status(conn,uid):
    VIEWS._verified(conn,uid)
    # An unsuccessful generation has no outbox_id, so mailbox-only joins
    # silently hid blocked/needs-review work from the employee who owns it.
    # Scope by current customer and task owner, and require proven mailbox
    # attribution for every generation already linked to a draft.
    mail_where,mail_args=PRIVATE.email_row(conn,uid,"o","email_outbox")
    rows=[dict(r) for r in conn.execute("""SELECT g.id,g.task_id,g.customer_id,
       g.status,g.block_reason,g.summary,g.generated_at,g.focus_products_json,
       g.unsupported_products_json,g.risk_flags_json,g.outbox_id,
       c.name AS customer_name,
       t.due_date,t.action,k.email AS contact_email
       FROM email_followup_generation g
       JOIN customers c ON c.id=g.customer_id
       JOIN tasks t ON t.id=g.task_id AND t.customer_id=g.customer_id
       LEFT JOIN contacts k ON k.id=g.contact_id
       WHERE c.owner_user_id=? AND (t.assigned_user_id IS NULL OR t.assigned_user_id=?)
         AND (g.outbox_id IS NULL OR EXISTS (
             SELECT 1 FROM email_outbox o WHERE o.id=g.outbox_id
               AND o.customer_id=g.customer_id AND """+mail_where+"""))
       ORDER BY COALESCE(g.generated_at,g.updated_at) DESC,g.id DESC LIMIT 70""",
       (uid,uid,*mail_args))]
    for row in rows:
        for key,out in (("focus_products_json","focus_products"),
                        ("unsupported_products_json","unsupported_products"),
                        ("risk_flags_json","risk_flags")):
            try:row[out]=json.loads(row.pop(key) or "[]")
            except (ValueError,TypeError):row[out]=[]
    counts={state:sum(1 for x in rows if x["status"]==state)
            for state in ("generated","needs_review","blocked","failed")}
    provider=AI_PROVIDER.provider_status()
    safe_provider={key:provider.get(key) for key in
        ("mode","model","configured","enabled","paused","callable")}
    candidates=FOLLOWUP_SYNC.due_candidates(conn,100,owner_user_id=uid)
    return {"ok":True,"provider":safe_provider,
            "enabled":FOLLOWUP_SYNC._ENABLED,
            "interval_seconds":FOLLOWUP_SYNC._INTERVAL,
            "candidates":candidates,"recent":rows,"counts":counts,
            "scope":"signed_employee_owned_tasks_and_mailboxes",
            "worker_not_commissioned":not FOLLOWUP_SYNC._ENABLED}


def ai_reply_status(conn,uid):
    VIEWS._verified(conn,uid)
    pred,args=PRIVATE.analyzed_reply(conn,uid,"a")
    # The shared original UI renders rich analysis details, not just five
    # summary columns. Only include linked draft IDs when the *sending*
    # mailbox also belongs to this signed employee (a customer owner alone
    # cannot prove authority over another employee's draft).
    own_mail,own_args=PRIVATE.email_row(conn,uid,"o","email_outbox")
    rows=[dict(r) for r in conn.execute("""SELECT a.id,a.customer_id,a.inbound_id,
       a.status,a.summary,a.suggested_intent,a.suggested_next_step,
       a.analyzed_at,a.updated_at,a.confidence,a.reply_subject,a.reply_body,
       a.requested_products_json,a.unsupported_products_json,
       a.requested_actions_json,a.questions_json,a.risk_flags_json,
       a.error,a.failure_count,a.next_retry_at,
       CASE WHEN EXISTS(SELECT 1 FROM email_outbox o
           WHERE o.id=a.reply_outbox_id AND o.customer_id=a.customer_id
             AND """+own_mail+""") THEN a.reply_outbox_id ELSE NULL END reply_outbox_id,
       i.from_name,i.from_addr,i.subject inbound_subject,
       i.received_at_bj,c.name AS customer_name
       FROM email_reply_analysis a
       JOIN email_inbound i ON i.id=a.inbound_id
       JOIN customers c ON c.id=a.customer_id
       WHERE """+pred+" AND c.owner_user_id=? ORDER BY a.analyzed_at DESC,a.id DESC LIMIT 100",
       (*own_args,*args,uid))]
    for row in rows:
        for key in ("requested_products_json","unsupported_products_json",
                    "requested_actions_json","questions_json","risk_flags_json"):
            try:
                value=json.loads(row.pop(key) or "[]")
                row[key[:-5]]=value if isinstance(value,list) else []
            except (ValueError,TypeError):
                row[key[:-5]]=[]
        revision=conn.execute("""SELECT revision_no,feedback_text,created_at
             FROM email_reply_analysis_revision WHERE analysis_id=?
             ORDER BY revision_no DESC LIMIT 1""",(row["id"],)).fetchone()
        row["revision_no"]=int(revision["revision_no"] or 1) if revision else 1
        row["human_feedback"]=revision["feedback_text"] if revision else None
        row["reanalyzed_at"]=revision["created_at"] if revision else None
        # Quote drafting has its own gated owner/mailbox backend; do not
        # advertise a direct AI-draft button on this read-only tool.
        row["quote_preparation_available"]=False
    counts={}
    for status in ("analyzed","needs_review","failed","pending"):
        counts[status]=conn.execute("""SELECT COUNT(*) FROM email_reply_analysis a
            JOIN email_inbound i ON i.id=a.inbound_id
            JOIN customers c ON c.id=a.customer_id
            WHERE """+pred+" AND c.owner_user_id=? AND a.status=?",
            (*args,uid,status)).fetchone()[0]
    inbound_pred,inbound_args=PRIVATE.email_row(conn,uid,"i","email_inbound")
    import database_access as DB_ACCESS
    retry_cond=DB_ACCESS.sql_for(
        conn,
        sqlite="datetime(a.next_retry_at)<=datetime('now','localtime')",
        pg="(btrim(a.next_retry_at)<>'' AND CAST(a.next_retry_at AS timestamp)<=now() AT TIME ZONE 'Asia/Shanghai')",
    )
    pending=[dict(r) for r in conn.execute(f"""SELECT i.id inbound_id,i.customer_id,
       i.from_name,i.from_addr,i.subject,i.body_text,i.received_at_bj,
       c.name AS customer_name,
       COALESCE(a.status,'pending') AS analysis_status
       FROM email_inbound i JOIN customers c ON c.id=i.customer_id
       LEFT JOIN email_reply_analysis a ON a.inbound_id=i.id
       WHERE i.kind='reply' AND i.match_status='applied'
         AND i.ai_ignored_at IS NULL AND c.owner_user_id=?
         AND """+inbound_pred+f"""
         AND NOT EXISTS(SELECT 1 FROM email_inquiry_intake q
             WHERE q.inbound_id=i.id AND q.state NOT IN
               ('ready','needs_review','not_inquiry'))
         AND (a.id IS NULL OR
             (a.status='failed' AND COALESCE(a.failure_count,0)<?
              AND (a.next_retry_at IS NULL OR
                   {retry_cond})))
       ORDER BY COALESCE(i.received_at_bj,i.created_at) DESC,i.id DESC LIMIT 40""",
       (uid,*inbound_args,getattr(AI_SYNC,"_MAX_FAILED_ATTEMPTS",3)))]
    worker=AI_SYNC.worker_status()
    return {"provider":worker["provider"],"enabled":worker["enabled"],
            "background_authorized":worker["authorized"],
            "thread_alive":worker["running"],
            "interval_seconds":worker.get("interval_seconds"),
            "last_cycle":worker["last_cycle"],
            "worker":worker,"recent":rows,"pending":pending,
            "counts":counts,
            "action_capabilities":{"single_analyze":True,
                 "bulk_analyze":True,"ignore":True,
                 "reanalyze":True,"draft":True},
            "inquiry_intake":{"recent":[],"counts":{}},
            "scope":"owner_and_mailbox_scoped_shared_reply_ai"}


def intake_overview(conn,uid):
    VIEWS._verified(conn,uid)
    # Reuse the SAME read-only research + trial + agent-token funnel that
    # serves Alex. The previous employee adapter quietly discarded both
    # progress and blockers, so Iris saw an indefinitely idle customer pool.
    report=INTAKE.overview_for_owner(conn,uid)
    return {**report,"can_review_intake":False,
            "scope":"own_staff_intake_requests_only",
            "owner_user_id":uid}
