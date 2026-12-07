"""Original web/app.js contracts for personal mail/notifications and shared leads.

This is a server-side adapter only. No employee HTML/JS forks and no global
CRM API fallback. Private records require a verifiable personal mailbox ID.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sqlite_connection_policy as SQLITE
import database_access as DB_ACCESS
from contextlib import closing
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo

import multi_sales_private_channels as PRIVATE
import multi_sales_employee_operations as OPS
import prospect_score_service as PSS
import multi_sales_personal_release_m672 as PERSONAL_RELEASE
import multi_sales_legacy_approval_restore as LEGACY_RESTORE
import multi_sales_sent_parent_proof as SENT_PARENT
import email_local_hours_policy as LOCAL_HOURS
import email_engagement_history_projection as ENG_HISTORY


def _verified(conn,uid):
    OPS._verify(conn,uid)


import email_terminal_review_policy as TERMINAL_REVIEW


def approvals(conn:sqlite3.Connection,uid:str,*,sent_history_limit:int=20):
    _verified(conn,uid)
    import multi_sales_employee_content_review_m691 as CONTENT_REVIEW
    reviewed_rows={}
    if DB_ACCESS.table_exists(conn,"personal_email_content_reviews"):
        reviewed_rows={r["email_id"]:dict(r) for r in conn.execute(
            """SELECT * FROM personal_email_content_reviews
               WHERE reviewed_by_user_id=?""",(uid,))}
    where,args=PRIVATE.email_row(conn,uid,"e","email_outbox")
    stmt=""" FROM email_outbox e JOIN customers c ON c.id=e.customer_id
      LEFT JOIN contacts ct ON ct.id=e.contact_id
      LEFT JOIN tasks t ON t.id=e.task_id WHERE """+where
    statuses=("draft","awaiting_approval","approved","scheduled",
              "sending","failed","delivery_unconfirmed")
    placeholders=",".join("?" for _ in statuses)
    rows=conn.execute("""SELECT e.*,c.name AS customer_name,
         c.country AS customer_country,c.status AS customer_status,
         c.excluded AS customer_excluded,c.merged_into AS customer_merged_into,
         ct.name AS contact_name,ct.email AS contact_email,
         ct.is_do_not_send AS contact_do_not_send,
         """+DB_ACCESS.latest_approval_analysis_sql(conn)+""",
         t.action AS task_action,t.status AS task_status,
         (SELECT l.reason FROM change_log l
          WHERE l.entity='email_outbox' AND l.entity_id=e.id
            AND l.field='review_held_at'
            AND l.new_value IS NOT NULL AND trim(l.new_value)<>''
          ORDER BY l.id DESC LIMIT 1) AS hold_audit_reason """+stmt+
         " AND e.status IN ("+placeholders+") AND NOT ("+
         TERMINAL_REVIEW.TERMINAL_TEST_SQL+
         ") ORDER BY e.updated_at DESC,e.id DESC LIMIT 500",
         (*args,*statuses)).fetchall()
    terminal_history=TERMINAL_REVIEW.history(conn,where,args)
    items=[]
    release_by_account={}
    has_handoffs=bool(DB_ACCESS.table_exists(conn,"personal_email_handoff_intents"))
    has_immediates=bool(DB_ACCESS.table_exists(conn,"personal_email_immediate_intents"))
    import lanjing_web_form_reply_evidence as WEB_FORM_REPLY
    from approval_evidence_repository import EvidenceRepository
    evidence_repo=EvidenceRepository(conn)
    personal_ids=[r["id"] for r in rows if r["mailbox_account_id"]]
    handoff_by_email={}
    if personal_ids and has_handoffs:
        for offset in range(0,len(personal_ids),150):
            chunk=personal_ids[offset:offset+150]
            ph=",".join("?" for _ in chunk)
            for hr in conn.execute(
                """SELECT email_id,state,remote_msgid,approved_content_hash,
                          send_at_beijing,mailbox_account_id
                   FROM personal_email_handoff_intents
                   WHERE sales_owner_user_id=? AND email_id IN ("""+ph+")",
                (uid,*chunk),
            ):
                handoff_by_email[hr["email_id"]]=hr
    immediate_by_email={}
    if personal_ids and has_immediates:
        for offset in range(0,len(personal_ids),150):
            chunk=personal_ids[offset:offset+150]
            ph=",".join("?" for _ in chunk)
            for ir in conn.execute(
                """SELECT email_id,state FROM personal_email_immediate_intents
                   WHERE sales_owner_user_id=? AND email_id IN ("""+ph+")",
                (uid,*chunk),
            ):
                immediate_by_email[ir["email_id"]]=ir
    budget_cache={}
    for row in rows:
        raw_row=dict(row)
        # Preserve original immutable metadata before converting fields to
        # JSON presentation objects: the origin proof reads server audit.
        # Fast-skip rows that cannot be manual web-form replies (same predicates
        # checked at the top of verified_manual_form_response).
        if (raw_row.get("ai_provider") or raw_row.get("ai_prompt_version")
                or raw_row.get("reply_to_inbound_id") or raw_row.get("in_reply_to")):
            form_reply=False
        else:
            form_reply=WEB_FORM_REPLY.verified_manual_form_response(
                conn,raw_row,repository=evidence_repo)
        d=dict(raw_row)
        owner_manual_slot=LOCAL_HOURS.owner_manual_time(d)
        for field,target,default in (("attachments_json","attachments",[]),
                ("recipient_results_json","recipient_results",[]),
                ("bounced_recipients_json","bounced_recipients",[]),
                ("ai_metadata_json","ai_metadata",{}),
                ("ai_risk_flags_json","ai_risk_flags",[]),
                ("followup_risk_flags_json","followup_risk_flags",[])):
            try:d[target]=json.loads(d.get(field) or json.dumps(default))
            except (TypeError,json.JSONDecodeError):d[target]=default
            d.pop(field,None)
        # Any valid approval MUST match immutable content hash AND explicit
        # approval state. No need to call the actual send/schedule service.
        d["approval_valid"]=(d.get("approval_status")=="approved" and
            bool(d.get("approved_content_hash")) and
            d.get("approved_content_hash")==d.get("content_hash"))
        decision=reviewed_rows.get(d["id"])
        d["content_review_valid"]=CONTENT_REVIEW._valid(conn,decision,d,uid)
        d["content_reviewed_at"]=decision["reviewed_at"] if d["content_review_valid"] else None
        d["source_kind"]="manual"
        d["external_id"]=d["id"]
        d["personal_email"]=bool(d.get("mailbox_account_id"))
        # Match the original approval list's time flags for employee drafts.
        d["verified_web_form_reply"]=bool(form_reply)
        d["manual_send_time_override"]=owner_manual_slot
        d["development_local_hours_required"]=bool(
            LOCAL_HOURS.is_development(d) and not form_reply and not owner_manual_slot)
        raw_time=str(d.get("send_at_beijing") or "").strip()
        try:
            planned=datetime.fromisoformat(raw_time.replace("T"," ")) if raw_time else None
            if planned and planned.tzinfo is not None:
                planned=planned.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
            d["planned_time_expired"]=bool(raw_time and
                (planned is None or planned<=datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)))
        except (ValueError,TypeError,OverflowError):
            d["planned_time_expired"]=bool(raw_time)
        intent=handoff_by_email.get(d["id"]) if d["personal_email"] else None
        instant=immediate_by_email.get(d["id"]) if d["personal_email"] else None
        d["personal_handoff_state"]=intent["state"] if intent else None
        d["personal_immediate_state"]=instant["state"] if instant else None
        if d["personal_email"]:
            d['outbound_parent_verified']=bool(
                (d.get('in_reply_to') or d.get('references_json'))
                and SENT_PARENT.exact_parent(conn,dict(row)))
            # Legacy 4192 -> 4193 migration left needs_attention=1 as a
            # review marker. Once this exact outbound-parent follow-up has
            # subsequently been approved by its real owner and the source
            # SENT mail/thread is independently proven, the migration
            # marker must not be shown as an active thread error. Keep the
            # persisted audit field unchanged and all separate risk checks.
            legacy_parent_attention_resolved=bool(
                d.get('needs_attention') and d.get('approval_valid')
                and d.get('status') in ('approved','scheduled','sending')
                and d.get('outbound_parent_verified')
                and d.get('ai_metadata',{}).get('step6_migrated_legacy')
                and not d.get('error') and not d.get('review_held_at')
                and not d.get('delivery_status')
                and not d.get('ai_analysis_status')
                and not d.get('customer_excluded')
                and not d.get('customer_merged_into')
                and not d.get('contact_do_not_send')
                and not d.get('ai_origin_blocked')
                and not d.get('ai_risk_flags')
                and not d.get('followup_risk_flags'))
            # A migrated FIRST TOUCH does not have a parent thread. Its
            # initial migration warning is obsolete after real approval
            # and an acknowledged immutable 4193 personal queue handoff.
            # This proves the CRM schedule, not SMTP delivery. Do NOT
            # suppress unrelated bounces, mailbox issues or risk flags.
            legacy_scheduled_attention_resolved=bool(
                d.get('needs_attention') and d.get('approval_valid')
                and d.get('status')=='scheduled'
                and d.get('ai_metadata',{}).get('step6_migrated_legacy')
                and intent and intent['state']=='accepted'
                and intent['mailbox_account_id']==d['mailbox_account_id']
                and intent['approved_content_hash']==d['approved_content_hash']
                and intent['send_at_beijing']==d['send_at_beijing']
                and intent['remote_msgid']
                and intent['remote_msgid']==d.get('email_mcp_msgid')
                and d.get('scheduled_at')
                and not d.get('smtp_message_id') and not d.get('sent_at')
                and not d.get('error') and not d.get('review_held_at')
                and not d.get('delivery_status')
                and not d.get('ai_analysis_status')
                and not d.get('customer_excluded')
                and not d.get('customer_merged_into')
                and not d.get('contact_do_not_send')
                and not d.get('ai_origin_blocked')
                and not d.get('ai_risk_flags')
                and not d.get('followup_risk_flags'))
            d['legacy_parent_attention_resolved']=legacy_parent_attention_resolved
            d['legacy_scheduled_attention_resolved']=legacy_scheduled_attention_resolved
            d['needs_attention_display']=bool(
                d.get('needs_attention') and not (
                    legacy_parent_attention_resolved
                    or legacy_scheduled_attention_resolved))
            aid=d["mailbox_account_id"]
            if aid not in release_by_account:
                release_by_account[aid]=PERSONAL_RELEASE.inspect(conn,uid,aid)
            release=release_by_account[aid]
            no_intent=intent is None and instant is None
            prepared_only=bool(intent and intent["state"]=="prepared" and instant is None)
            recoverable_unconfirmed=bool(intent and intent["state"]=="needs_reconcile"
                                        and instant is None)
            legacy_recoverable=bool(no_intent and
                LEGACY_RESTORE.eligible(conn,uid,raw_row,release=release))
            d['legacy_approval_restorable']=legacy_recoverable
            d["personal_release"]=release
            d["approval_available"]=bool(
                (release["approval_available"] or legacy_recoverable)
                and no_intent and d.get("status") in ("draft","awaiting_approval")
                and not d.get("review_held_at"))
            d["schedule_available"]=bool(release["schedule_available"]
                and (no_intent or prepared_only or recoverable_unconfirmed)
                and d.get("status")=="approved"
                and d.get("approval_valid") and d.get("send_at_beijing"))
            d["cancel_available"]=bool(release["cancel_reconcile_available"]
                and intent and intent["state"]=="accepted" and d.get("status")=="scheduled")
            d["reconcile_available"]=bool(intent and intent["state"] in
                ("prepared","in_flight","needs_reconcile","accepted",
                 "delivery_unknown","cancel_requested"))
            d["send_available"]=bool(release["immediate_send_available"]
                and no_intent and d.get("status")=="approved"
                and d.get("approval_valid") and not d.get("review_held_at")
                and not d.get("send_at_beijing") and d.get("reply_to_inbound_id"))
            d["approval_block_reason"]=(('' if legacy_recoverable else
                release["approval_block_reason"])
                or ("已有个人交接记录；不可重复批准" if not no_intent else ""))
            d["schedule_block_reason"]=(release["schedule_block_reason"]
                or ("已有个人交接记录；请核对原定时状态"
                    if not (no_intent or prepared_only or recoverable_unconfirmed) else ""))
        else:
            d['legacy_parent_attention_resolved']=False
            d['legacy_scheduled_attention_resolved']=False
            d['needs_attention_display']=bool(d.get('needs_attention'))
            d["approval_available"]=False
            d["schedule_available"]=False
            d["cancel_available"]=False
            d["reconcile_available"]=False
            d["approval_block_reason"]="未绑定当前员工个人邮箱"
            d["schedule_block_reason"]="未绑定当前员工个人邮箱"
            d["send_available"]=False
        # The list is for review/navigation, not attachment editing. Do not
        # expose absolute employee-private staging paths in the list either.
        # The owner-scoped detail endpoint supplies opaque existing:index
        # references when the editor is actually opened.
        d["attachments"]=[
            os.path.basename(str(path).replace("\\","/"))
            for path in (d.get("attachments") or [])
        ]
        items.append(d)
    if items and DB_ACCESS.table_exists(conn,"lanjing_generic_draft_reviews"):
        # Personal-scoped rows only: never fetch a different employee's
        # private drafts merely to show reason on the held page.
        reviews={}
        held_ids=[x["id"] for x in items if x.get("review_held_at")]
        for offset in range(0,len(held_ids),150):
            chunk=held_ids[offset:offset+150]
            placeholders=",".join("?" for _ in chunk)
            for record in conn.execute("""SELECT email_id,state,reason,
                   deadline_date,research_attempts,replacement_email_id
                   FROM lanjing_generic_draft_reviews WHERE email_id IN ("""+
                   placeholders+")",chunk):
                reviews[record["email_id"]]=dict(record)
        for item in items:
            if item["id"] in reviews:
                item["generic_mailbox_review"]=reviews[item["id"]]
    if items and DB_ACCESS.table_exists(conn,"lanjing_manual_info_followup_requests"):
        # Include the live-thread mode in the normal approval list, not just
        # held drafts. The items are already owner/mailbox-scoped above.
        manual_ids=[x["id"] for x in items]
        for offset in range(0,len(manual_ids),150):
            batch=manual_ids[offset:offset+150]
            if not batch:continue
            placeholders=",".join("?" for _ in batch)
            for mr in conn.execute(
                    """SELECT email_id,mode,max_contacts,state,requested_at,
                              original_recipient,proposed_contact_id,
                              new_email_id,deadline_date,last_reason,updated_at
                       FROM lanjing_manual_info_followup_requests
                       WHERE email_id IN ("""+placeholders+")",batch):
                for item in items:
                    if item["id"]==mr["email_id"]:
                        item["manual_info_handoff"]=dict(mr)
                        break
            if DB_ACCESS.table_exists(conn,"lanjing_manual_info_followup_targets"):
                for target in conn.execute(
                        """SELECT t.email_id,t.contact_id,t.new_email_id,
                                  t.state,t.reason,t.attempts,t.updated_at,
                                  c.name AS contact_name,c.role AS contact_role,
                                  c.email AS contact_email
                           FROM lanjing_manual_info_followup_targets t
                           LEFT JOIN contacts c ON c.id=t.contact_id
                           WHERE t.email_id IN ("""+placeholders+") "
                        "ORDER BY t.updated_at,t.contact_id",batch):
                    for item in items:
                        if (item["id"]==target["email_id"] and
                                item.get("manual_info_handoff")):
                            item["manual_info_handoff"].setdefault(
                                "targets",[]).append(dict(target))
                            break
            # A manual request must expose actual research execution, not
            # falsely call a durable request 'AI researching' before its
            # first new Provider call. Scope to the already owner-filtered
            # email rows; historical attempt_count is NOT this request's.
            relevant=[item for item in items if item["id"] in batch
                      and item.get("manual_info_handoff",{}).get("mode")=="parallel"]
            if relevant and DB_ACCESS.table_exists(conn,"crm_procurement_research"):
                by_customer={r["customer_id"]:dict(r) for r in conn.execute(
                    """SELECT customer_id,status,next_due_at,last_error,
                              updated_at FROM crm_procurement_research
                       WHERE customer_id IN ("""+
                    ",".join("?" for _ in relevant)+")",
                    [item["customer_id"] for item in relevant])}
                has_provider=bool(DB_ACCESS.table_exists(conn,"provider_call_audit"))
                audit_by_cust={}
                if has_provider:
                    rel_cids=list(dict.fromkeys(item["customer_id"] for item in relevant))
                    min_req=min(item["manual_info_handoff"]["requested_at"] for item in relevant)
                    for ar in conn.execute(
                        """SELECT customer_id,status,started_at
                           FROM provider_call_audit
                           WHERE task_name='discover_procurement_contacts_v1'
                             AND started_at>=? AND customer_id IN ("""+
                        ",".join("?" for _ in rel_cids)+")",
                        (min_req,*rel_cids),
                    ):
                        audit_by_cust.setdefault(ar["customer_id"],[]).append(dict(ar))
                from procurement_schedule_policy import worker_snapshot
                for item in relevant:
                    progress=item["manual_info_handoff"]
                    progress["research_worker"]=worker_snapshot(
                        conn,item["customer_id"],by_customer.get(item["customer_id"]),
                        owner_user_id=uid,budget_cache=budget_cache)
                    if has_provider:
                        req_at=progress["requested_at"]
                        matched=[x for x in audit_by_cust.get(item["customer_id"],[])
                                 if (x.get("started_at") or "")>=req_at]
                        progress["request_research_calls"]=len(matched)
                        progress["request_research_completed"]=sum(
                            1 for x in matched if x.get("status")=="completed")
                        progress["last_research_call_at"]=max(
                            (x.get("started_at") for x in matched if x.get("started_at")),
                            default=None)
    count=lambda *states:sum(1 for i in items if i["status"] in states)
    today=datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    own_sent_sql=("SELECT count(*) FROM email_outbox e WHERE "+where+
        " AND e.status IN ('sent','sent_archive_failed')")
    sent_total=conn.execute(own_sent_sql,args).fetchone()[0]
    sent_today=conn.execute(own_sent_sql+
        " AND substr(COALESCE(e.sent_at,e.updated_at),1,10)=?",(*args,today)).fetchone()[0]
    history_limit=max(0,min(sent_history_limit,100))
    tracking_fields,tracking_joins=ENG_HISTORY.sql_parts(conn)
    history=[dict(x) for x in conn.execute("""SELECT e.id,e.customer_id,
        e.to_addr,e.cc,e.subject,e.status,e.sent_at,e.updated_at,
        e.delivery_status,e.smtp_status,e.archive_status,e.last_bounce_reason,
        c.name AS customer_name,c.country AS customer_country,
        ct.name AS contact_name,ct.email AS contact_email,
        """+tracking_fields+"""
        FROM email_outbox e JOIN customers c ON c.id=e.customer_id
        LEFT JOIN contacts ct ON ct.id=e.contact_id """+tracking_joins+
        " WHERE "+where+
        " AND e.status IN ('sent','sent_archive_failed')"
        " ORDER BY COALESCE(e.sent_at,e.updated_at) DESC,e.id DESC LIMIT ?",
        (*args,history_limit))]
    # Research is its own durable business operation. Keep it visible after
    # the source info email leaves the approval list and moves to Sent, while
    # enforcing EXACTLY the same employee/customer scope as the mail list.
    parallel_research=[]
    if DB_ACCESS.table_exists(conn,"lanjing_manual_info_followup_requests"):
        source_rows=conn.execute(
            """SELECT r.email_id,r.mode,r.max_contacts,r.state,r.requested_at,
                      r.original_recipient,r.deadline_date,r.last_reason,
                      r.updated_at,e.customer_id,e.status AS email_status,
                      e.review_held_at AS origin_review_held_at,
                      c.name AS customer_name
               FROM lanjing_manual_info_followup_requests r
               JOIN email_outbox e ON e.id=r.email_id
               JOIN customers c ON c.id=e.customer_id
               WHERE """+where+
            """ AND r.mode='parallel'
               ORDER BY r.requested_at DESC,r.email_id DESC LIMIT 50""",args).fetchall()
        if source_rows:
            src_records=[dict(s) for s in source_rows]
            src_email_ids=list(dict.fromkeys(r["email_id"] for r in src_records))
            src_cust_ids=list(dict.fromkeys(r["customer_id"] for r in src_records))
            targets_by_email={}
            if DB_ACCESS.table_exists(conn,"lanjing_manual_info_followup_targets"):
                ph=",".join("?" for _ in src_email_ids)
                for t in conn.execute(
                    """SELECT t.email_id,t.contact_id,t.new_email_id,t.state,t.reason,
                              t.attempts,c.name AS contact_name,
                              c.role AS contact_role,c.email AS contact_email
                       FROM lanjing_manual_info_followup_targets t
                       LEFT JOIN contacts c ON c.id=t.contact_id
                       WHERE t.email_id IN ("""+ph+""")
                       ORDER BY t.updated_at,t.contact_id""",
                    src_email_ids,
                ):
                    td=dict(t)
                    eid=td.pop("email_id")
                    targets_by_email.setdefault(eid,[]).append(td)
            proc_by_cust={}
            has_proc=bool(DB_ACCESS.table_exists(conn,"crm_procurement_research"))
            if has_proc:
                ph=",".join("?" for _ in src_cust_ids)
                for pr in conn.execute(
                    """SELECT customer_id,status,next_due_at,last_error,updated_at
                       FROM crm_procurement_research WHERE customer_id IN ("""+ph+")",
                    src_cust_ids,
                ):
                    proc_by_cust[pr["customer_id"]]=dict(pr)
            pr_audit_by_cust={}
            has_pr_audit=bool(DB_ACCESS.table_exists(conn,"provider_call_audit"))
            if has_pr_audit:
                min_req=min(r["requested_at"] for r in src_records)
                ph=",".join("?" for _ in src_cust_ids)
                for ar in conn.execute(
                    """SELECT customer_id,status,started_at
                       FROM provider_call_audit
                       WHERE task_name='discover_procurement_contacts_v1'
                         AND started_at>=? AND customer_id IN ("""+ph+")",
                    (min_req,*src_cust_ids),
                ):
                    pr_audit_by_cust.setdefault(ar["customer_id"],[]).append(dict(ar))
            from procurement_schedule_policy import worker_snapshot
            for record in src_records:
                progress={k:record[k] for k in (
                    "email_id","mode","max_contacts","state","requested_at",
                    "original_recipient","deadline_date","last_reason","updated_at")}
                progress["targets"]=targets_by_email.get(record["email_id"],[])
                if has_proc:
                    progress["research_worker"]=worker_snapshot(
                        conn,record["customer_id"],proc_by_cust.get(record["customer_id"]),
                        owner_user_id=uid,budget_cache=budget_cache)
                if has_pr_audit:
                    req_at=record["requested_at"]
                    matched=[x for x in pr_audit_by_cust.get(record["customer_id"],[])
                             if (x.get("started_at") or "")>=req_at]
                    progress["request_research_calls"]=len(matched)
                    progress["request_research_completed"]=sum(
                        1 for x in matched if x.get("status")=="completed")
                    progress["last_research_call_at"]=max(
                        (x.get("started_at") for x in matched if x.get("started_at")),
                        default=None)
                parallel_research.append({
                    "id":record["email_id"],"customer_id":record["customer_id"],
                    "customer_name":record["customer_name"],
                    "to_addr":record["original_recipient"],
                    "status":record["email_status"],
                    "review_held_at":record["origin_review_held_at"],
                    "manual_info_handoff":progress})
    return {"items":items,"sent_history":history,
            "parallel_research":parallel_research,
            "sent_history_limit":history_limit,
            "terminal_failure_history":terminal_history,"counts":{
        "total":len(items),
        "awaiting_approval":sum(1 for i in items
            if i["status"]=="awaiting_approval" and not i.get("review_held_at")),
        "draft":sum(1 for i in items
            if i["status"]=="draft" and not i.get("review_held_at")),
        "approved":sum(1 for i in items if i["approval_valid"]),
        "scheduled":count("scheduled","sending"),
        "attention":sum(1 for i in items
            if (i["status"] in ("failed","delivery_unconfirmed")
                or i.get("needs_attention_display"))
            and (not i.get("review_held_at")
                 or i["status"] in ("failed","delivery_unconfirmed"))),
        "held":sum(1 for i in items if i.get("review_held_at")),
        "sent":sent_total,"sent_today":sent_today,
        "content_reviewed":sum(1 for i in items if i["content_review_valid"]),
        "legacy_ai_scheduled":0,"legacy_ai_review":0},
        "scope":"current_employee_mailbox_only","send_enabled":False}


def wa_approvals(conn,uid):
    _verified(conn,uid)
    # No validated private WA source/binding exists for Iris. Returning old
    # company-global WA drafts would leak Alex correspondence. Fail closed.
    return {"items":[],"counts":{k:0 for k in
        ("awaiting_approval","draft","approved","scheduled","attention","sent")},
        "scope":"current_employee_whatsapp_only","channel_ready":False}


def _notification_scope(conn,uid):
    """One source-scoped predicate for list, unread count, and mark-read.

    Never use just customer ownership to authorize email/bounce notices.
    """
    _verified(conn,uid)
    # Do not infer email ownership from customer owner. A notification linked
    # to an email/DSN requires an explicit source-bound mailbox match.
    em,em_args=PRIVATE.email_row(conn,uid,"e","email_outbox")
    bo,bo_args=PRIVATE.email_row(conn,uid,"b","email_bounces")
    allowed=("""((n.outbox_id IS NOT NULL AND EXISTS
      (SELECT 1 FROM email_outbox e WHERE e.id=n.outbox_id AND """+em+
      """)) OR (n.bounce_id IS NOT NULL AND EXISTS
      (SELECT 1 FROM email_bounces b WHERE b.id=n.bounce_id AND """+bo+
      """)) OR (n.outbox_id IS NULL AND n.bounce_id IS NULL
      AND n.kind IN ('customer_assignment','customer_note','business_task')
      AND EXISTS (SELECT 1 FROM customers c
                  WHERE c.id=n.customer_id AND c.owner_user_id=?)))""")
    args=[*em_args,*bo_args,uid]
    src=""" FROM crm_notifications n
      LEFT JOIN crm_notification_user_receipts r
        ON r.notification_id=n.id AND r.user_id=?
      LEFT JOIN customers c ON c.id=n.customer_id
      WHERE """+allowed
    return src,(uid,*args)


def notifications(conn,uid,*,limit:int=150,unread_only:bool=False):
    src,args=_notification_scope(conn,uid)
    is_unread="COALESCE(r.seen_occurrence_count,0)<n.occurrence_count"
    rows=conn.execute("""SELECT n.*,c.name AS customer_name,
      COALESCE(r.seen_occurrence_count,0) AS seen_count """+src+
      (" AND "+is_unread if unread_only else "")+
      " ORDER BY n.last_occurred_at DESC,n.id DESC LIMIT ?",
      (*args,max(1,min(int(limit),300)))).fetchall()
    data=[]
    for row in rows:
        item=dict(row)
        item["is_read"]=int(item.pop("seen_count") >= item["occurrence_count"])
        data.append(item)
    total,unread,opened=conn.execute("""SELECT COUNT(*),
      COALESCE(SUM(CASE WHEN """+is_unread+" THEN 1 ELSE 0 END),0),"+
      "COALESCE(SUM(CASE WHEN n.is_resolved=0 THEN 1 ELSE 0 END),0)"+src,
      args).fetchone()
    return {"ok":True,"items":data,
            "counts":{"total":total,"unread":unread,"open":opened},
            "scope":"current_employee_notifications"}


def _mark_notifications(conn,uid,notice_id:str|None):
    # IMPORTANT: same account-scoped authorization as the notifications
    # API, but not the 300-card list limit. '全部已读' must really mark ALL
    # visible notifications even when the UI shows only the latest 150.
    # Also allow individually marking an old notification not in the list.
    src,args=_notification_scope(conn,uid)
    where_id=" AND n.id=?" if notice_id is not None else ""
    rows=conn.execute("""SELECT n.id,n.occurrence_count,
       COALESCE(r.seen_occurrence_count,0) AS seen_count """+src+where_id,
       (*args,notice_id) if notice_id is not None else args).fetchall()
    if notice_id is not None and not rows:
        raise PermissionError("Notification is not visible to this employee")
    choices=[row for row in rows if row["seen_count"]<row["occurrence_count"]]
    from db import now_str
    for row in choices:
        conn.execute("""INSERT INTO crm_notification_user_receipts(
          notification_id,user_id,seen_occurrence_count,read_at)
          VALUES(?,?,?,?) ON CONFLICT(notification_id,user_id)
          DO UPDATE SET seen_occurrence_count=excluded.seen_occurrence_count,
          read_at=excluded.read_at""",
          (row["id"],uid,row["occurrence_count"],now_str()))
    return {"ok":True,"marked":len(choices),"scope":"current_employee_only"}


def mark_notifications(db_path,uid,notice_id:str|None=None):
    # Transaction validates the exact current scope and mutates only receipts.
    from database_engine_config import selected_engine
    if selected_engine()=="postgresql":
        import db as CRM_DB
        opener=CRM_DB.get_conn()
    else:
        opener=SQLITE.open_connection(db_path,mode="rw",timeout=10)
    with closing(opener) as conn, conn:
        if selected_engine()!="postgresql":
            conn.row_factory=sqlite3.Row
        SQLITE.begin_write(conn)
        outcome=_mark_notifications(conn,uid,notice_id)
        conn.commit()
        return outcome


def prospect_summaries(conn,uid,*,limit:int=200,ids:str="",q:str="",
    status:str="",country:str="",buyer_fit:str="",min_priority:int=0,
    reviewable_only:bool=False,discovery_run_id:str="",offset:int=0):
    _verified(conn,uid)
    if len(q)>120 or len(ids)>10000:raise ValueError("Query too long")
    filters=["1=1"];args=[]
    target=[v for v in ids.split(",") if v.strip()][:200]
    if target:
        filters.append("p.id IN ("+",".join("?" for _ in target)+")")
        args.extend(target)
    for field,value in (("discovery_status",status),("country",country),
                        ("buyer_fit",buyer_fit),("discovery_run_id",discovery_run_id)):
        if value:
            filters.append("p."+field+"=?");args.append(value)
    if min_priority>0:
        filters.append("p.review_priority>=?");args.append(max(0,min(100,min_priority)))
    if reviewable_only:
        filters.extend(("p.discovery_status NOT IN ('rejected','promoted_to_crm')",
                        "p.country_validation_status<>'mismatch'",
                        "p.buyer_fit<>'supplier_peer'"))
    if q.strip():
        filters.append("(p.company_name LIKE ? OR p.domain LIKE ?)")
        args.extend(("%"+q.strip()+"%",)*2)
    source=" FROM prospect_candidates p WHERE "+" AND ".join(filters)
    total=conn.execute("SELECT count(*)"+source,args).fetchone()[0]
    data=[dict(row) for row in conn.execute(
        "SELECT p.id,p.company_name,p.discovery_status,p.buyer_fit,p.country,"
        "p.country_validation_status,p.review_priority,p.country_validation_reason,"
        "p.next_contact_review_at,p.contact_research_status,p.crm_customer_id,p.hold_reason"+
        source+" ORDER BY p.review_priority DESC,p.total_score DESC,p.updated_at DESC,p.id DESC LIMIT ? OFFSET ?",
        (*args,max(1,min(int(limit),300)),min(total,max(0,int(offset)))))]
    selected=[row["id"] for row in data]
    contacts,matches,scores={},{},{}
    if selected:
        slots=",".join("?" for _ in selected)
        contacts={row[0]:tuple(row)[1:] for row in conn.execute(
            """SELECT candidate_id,COUNT(*) total,
             SUM(CASE WHEN verification_status='accepted' THEN 1 ELSE 0 END) accepted,
             SUM(CASE WHEN is_gateway=1 THEN 1 ELSE 0 END) gateway,
             SUM(CASE WHEN is_gateway=1 AND verification_status='accepted' THEN 1 ELSE 0 END) accepted_gateway,
             SUM(CASE WHEN role_type IN ('procurement','supply_chain','rd','technical','product','management')
                 AND verification_status='accepted' THEN 1 ELSE 0 END) accepted_relevant
             FROM prospect_contacts WHERE candidate_id IN ("""+slots+") GROUP BY candidate_id",selected)}
        matches=dict(conn.execute("SELECT candidate_id,COUNT(*) FROM prospect_product_matches "
                     "WHERE candidate_id IN ("+slots+") GROUP BY candidate_id",selected))
        # Only persisted numeric scores are displayed. No JSON evidence
        # decoding, recalculation or score inference on the summary route.
        scores={row["candidate_id"]:{k:row[k] for k in
            ("total_score","product_score","industry_score")} for row in conn.execute(
            "SELECT candidate_id,total_score,product_score,industry_score FROM prospect_scores "
            "WHERE candidate_id IN ("+slots+")",selected)}
    items=[]
    for row in data:
        candidate=row["id"]
        stats=contacts.get(candidate,(0,0,0,0,0))
        match=matches.get(candidate,0)
        display_score=scores.get(candidate,{})
        items.append({"id":candidate,"company_name":row["company_name"],
          "discovery_status":row["discovery_status"],"buyer_fit":row["buyer_fit"],
          "country":row["country"],"country_validation_status":row["country_validation_status"],
          "review_priority":row["review_priority"],"country_validation_reason":row["country_validation_reason"],
          "next_contact_review_at":row["next_contact_review_at"],
          "contact_research_status":row["contact_research_status"],
          "review_due":False,"product_match_count":match,
          "contact_summary":{k:int(v or 0) for k,v in zip(
              ("total","accepted","gateway","accepted_gateway","accepted_relevant"),stats)},
          "v2_score":display_score,
          "source_summary":{},"buyer_icp_signal":{},
          "crm_customer_id":row["crm_customer_id"],"hold_reason":row["hold_reason"]})
    return {"ok":True,"items":items,"total":total,
            "company_shared":True,"sending":False,"promotion_enabled":False}


HUMAN_ACTION_WHERE = """t.status='open' AND t.is_send=0
       AND EXISTS (SELECT 1 FROM customers active_customer
           WHERE active_customer.id=t.customer_id
             AND COALESCE(active_customer.status,'') NOT IN ('不再开发','无效联系人','终止开发')
             AND COALESCE(active_customer.excluded,0)=0
             AND COALESCE(active_customer.merged_into,'')='')
       AND t.kind='action'
       AND COALESCE(t.note,'') NOT LIKE '【客户新回复待处理】%'
       AND COALESCE(t.processing_state,'') NOT IN (
           'research_paused_no_new_evidence','research_retry',
           'contact_verify_cooldown','loop_frozen',
           'awaiting_email_approval','awaiting_scheduled_send',
           'awaiting_followup_approval','awaiting_sent_followup_review',
           'claimed')
       AND t.outbound_account_id IS NULL
       AND NOT EXISTS (SELECT 1 FROM email_outbox eo WHERE eo.task_id=t.id)
       AND NOT EXISTS (SELECT 1 FROM whatsapp_outbox wo WHERE wo.task_id=t.id)
       AND (t.worker_state IS NULL OR t.worker_state='manual_only')
       AND NOT EXISTS (SELECT 1 FROM events e WHERE e.id=t.event_id
            AND e.channel IN ('email','wa','whatsapp'))
       AND NOT EXISTS (SELECT 1 FROM events e WHERE e.id=t.source_event_id
            AND e.channel IN ('email','wa','whatsapp'))
       AND NOT EXISTS (SELECT 1 FROM events e WHERE e.id=t.sent_event_id
            AND e.channel IN ('email','wa','whatsapp'))"""


def _manual_action_items(conn,uid):
    # This is the real *human action* pane, not the entire open task table.
    # Existing first_touch waiting-for-approval, follow-up cadence records,
    # and suspended technical research are separately represented in the
    # approval, follow-up and research projections. Calling them 'overdue
    # human tasks' double counts work and sends staff to the wrong workflow.
    items=[dict(r) for r in conn.execute("""SELECT t.*,c.name AS customer_name,
       c.country,c.priority AS customer_priority,c.status AS customer_status,
       c.excluded FROM tasks t JOIN customers c ON c.id=t.customer_id
       WHERE c.owner_user_id=? AND (t.assigned_user_id IS NULL OR t.assigned_user_id=?)
       AND """+HUMAN_ACTION_WHERE+
       " ORDER BY t.due_date ASC,t.id DESC LIMIT 250",(uid,uid))]
    import retained_human_stop_reason as STOP
    for t in items:
        t.update(STOP.presentation(t))
        t.update(primary_email=None,fallback_email=None,
                 is_p1_attention=False,p1_latest_conclusion=None,
                 p1_latest_checked_at=None,p1_latest_checked_by=None,
                 opportunity_context=None)
    return items


def original_workbench(conn,uid):
    """Original today's exact top-level keys, real owner-bound manual tasks.

    Never copy the global Alex Q.workbench projection (private email and WA
    facts are interleaved there). Worker/Agent controls remain uninitialized.
    """
    _verified(conn,uid)
    today_date=datetime.now(ZoneInfo("Asia/Shanghai")).date()
    today=today_date.isoformat()
    seven_day_end=(today_date+timedelta(days=7)).isoformat()
    items=_manual_action_items(conn,uid)
    overdue=[r for r in items if r.get("due_date") and r["due_date"][:10]<today]
    due_today=[r for r in items if str(r.get("due_date") or "")[:10]==today]
    # Exact seven-day plan window: tomorrow through day 7, inclusive.
    # Later jobs remain in the DB but cannot inflate the '7 天内' KPI.
    soon=[r for r in items if r.get("due_date")
          and today<r["due_date"][:10]<=seven_day_end]
    undated=[r for r in items if not r.get("due_date")]
    wa={"items":[],"counts":{"now":0,"no_tz":0},"window":{},
        "now_bj":"","no_tz":[],"touched_today":[],"closed":[],
        "independent_channel_ready":False}
    counts={k:0 for k in ("reply_pending","overdue","due_today","soon",
        "planned_today","planned_soon","today_work_plan_total",
        "today_work_plan_auto","worker_research_backlog",
        "worker_research_due_now","undated","info","waiting",
        "linkedin","ready","followup","stale","actionable_customers",
        "wa_now","wa_no_tz")}
    # The original Today view reads planned_today, not just overdue/due_today.
    # Returning zero hid the SAME eligible owner-bound tasks directly above.
    # No cross-account email/WA-linked tasks enter this projection.
    plan=[*overdue,*due_today]
    progress=_intake_progress(conn,uid)
    reply_pending=_real_reply_tasks(conn,uid)
    counts.update(reply_pending=len(reply_pending),
        overdue=len(overdue),due_today=len(due_today),soon=len(soon),
        planned_today=len(plan),planned_soon=len(soon),
        today_work_plan_total=len(plan),
        today_work_plan_auto=progress["due_now"],
        worker_research_backlog=progress["queued"],
        worker_research_due_now=progress["due_now"],
        undated=len(undated),
        actionable_customers=len({t["customer_id"] for t in
                                 [*reply_pending,*plan]}))
    return {"date":today,"overdue":overdue,"due_today":due_today,"soon":soon,
        "undated":undated,"ready":[],"info":[],"waiting":[],"followup":[],
        "stale":[],"linkedin":[],"reply_pending":reply_pending,
        "planned_today":plan,
        "planned_soon":soon,"wa":wa,"counts":counts,
        "today_work_plan":{"total":len(plan),
            "commercial_nodes":plan,"auto_research_eligible":progress["due_now"],
            "auto_priority_preview":[],"read_only":True},
        "worker_research_backlog":{"total":progress["queued"],"items":[],
            "due_now":progress["due_now"],"not_started":progress["pending"],
            "waiting_retry":progress["retry"],
            "research_completed_today":progress["done_today"],
            "approval_drafts_created_today":progress["drafts_today"]},
        "owner_intake_progress":progress,
        "scope":"current_employee_tasks_and_intake_research",
        "unavailable":{"whatsapp":"not_connected"}}


def _real_reply_tasks(conn,uid,*,limit:int=250):
    """Open, actionable reply work tied to a *proven* employee inbox event.

    Ownership of a shared customer alone never grants access to private
    email text. Ignore unmatched/unattributed mail, old handled reply tasks,
    and uncommissioned WhatsApp sources; do not synthesize reply tasks on
    workbench GET. Company-authenticated website inquiries may be shown for
    their CRM customer owner without claiming they were mailbox messages.
    """
    inbound,args=PRIVATE.email_row(conn,uid,"i","email_inbound")
    rows=conn.execute("""SELECT t.*,c.name AS customer_name,
        c.country,c.priority AS customer_priority,c.status AS customer_status,
        c.excluded,0 AS is_p1_attention
        FROM tasks t JOIN customers c ON c.id=t.customer_id
        JOIN events e ON e.id=t.event_id AND e.customer_id=t.customer_id
        WHERE c.owner_user_id=?
          AND (t.assigned_user_id IS NULL OR t.assigned_user_id=?)
          AND t.status='open' AND t.kind='action' AND t.is_send=0
          AND t.note LIKE '【客户新回复待处理】%'
          AND COALESCE(t.processing_state,'') NOT IN
              ('loop_frozen','claimed','awaiting_approval')
          AND e.direction='in'
          AND ((e.channel='email' AND e.event_type='客户回复'
               AND EXISTS(SELECT 1 FROM email_inbound i
                   WHERE i.event_id=e.id AND i.customer_id=t.customer_id
                     AND i.kind='reply' AND i.match_status='applied'
                     AND """+inbound+"""))
               OR (e.channel='web_form' AND e.event_type='询价'))
        ORDER BY t.created_at DESC,t.id DESC LIMIT ?""",
        (uid,uid,*args,max(1,min(int(limit),5000)))).fetchall()
    result=[dict(r) for r in rows]
    for item in result:
        item["opportunity_context"]=None
    return result


def original_task_worker(conn,uid):
    _verified(conn,uid)
    today=datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    items=_manual_action_items(conn,uid)
    tasks=([r for r in items if r.get("due_date") and r["due_date"][:10]<today]+
           [r for r in items if str(r.get("due_date") or "")[:10]==today])
    mode=(os.environ.get("CRM_TASK_WORK_ORCHESTRATOR_MODE","disabled")
          if os.environ.get("CRM_ORCHESTRATOR_ENABLED")=="1" else "disabled")
    mail_load=_private_mail_workload(conn,uid)
    return {"ok":True,"counts":{"human":len(tasks),"approval":mail_load["approval"],
            "waiting_ai":0,"recent":0},"human":tasks,"waiting_ai":[],
        "recent":[],"worker":{"mode":mode,
            "runtime":{"mode":mode,"scope":"company_shared_owner_tasks"}},
        "scope":"employee_manual_tasks_with_shared_worker_status"}


def _private_mail_workload(conn,uid):
    """Shared scope and count contract for workbench and agent queue.

    The customer's owner alone never confers access to a private mailbox.
    """
    where,args=PRIVATE.email_row(conn,uid,"e","email_outbox")
    row=conn.execute("""SELECT
        COALESCE(SUM(CASE WHEN e.status='awaiting_approval'
              AND e.approval_status='awaiting_approval'
              AND e.review_held_at IS NULL THEN 1 ELSE 0 END),0),
        COALESCE(SUM(CASE WHEN e.status IN ('failed','delivery_unconfirmed')
              OR (e.needs_attention=1 AND e.status IN
                  ('draft','awaiting_approval','approved','scheduled','sending'))
              THEN 1 ELSE 0 END),0)
        FROM email_outbox e WHERE """+where,args).fetchone()
    return {"approval":int(row[0]),"attention":int(row[1])}


def _intake_progress(conn,uid):
    """Owner-bound genuine research outcomes, never shared customer/prospect stats."""
    today=datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    # Reduce the job ledger to one row in SQL; do not materialize historical
    # research jobs merely to count them. Preserve date-prefix semantics.
    row=conn.execute("""SELECT COUNT(*),
        COALESCE(SUM(CASE WHEN j.status='done' THEN 1 ELSE 0 END),0),
        COALESCE(SUM(CASE WHEN j.status='needs_human' THEN 1 ELSE 0 END),0),
        COALESCE(SUM(CASE WHEN j.status='pending' THEN 1 ELSE 0 END),0),
        COALESCE(SUM(CASE WHEN j.status='retry' THEN 1 ELSE 0 END),0),
        COALESCE(SUM(CASE WHEN j.status IN ('pending','retry','running') THEN 1 ELSE 0 END),0),
        COALESCE(SUM(CASE WHEN j.status IN ('pending','retry','running')
            AND COALESCE(j.due_at,'')<>'' AND substr(j.due_at,1,10)<=? THEN 1 ELSE 0 END),0),
        COALESCE(SUM(CASE WHEN j.status='done' AND substr(j.updated_at,1,10)=? THEN 1 ELSE 0 END),0)
        FROM crm_intake_research_jobs j
        JOIN crm_customer_intake i ON i.id=j.intake_id
        JOIN customers c ON c.id=j.customer_id
        WHERE i.owner_user_id=? AND c.owner_user_id=?
          AND i.status='created_hold'""",(today,today,uid,uid)).fetchone()
    return {**dict(zip(("total","done","needs_evidence","pending","retry","queued","due_now","done_today"),row)),
        "drafts_today":conn.execute("""SELECT COUNT(*) FROM email_outbox e
            WHERE e.sales_owner_user_id=? AND e.mailbox_account_id IN (
                SELECT b.account_id FROM user_channel_bindings b
                WHERE b.user_id=? AND b.permission='owner' AND b.active=1)
            AND substr(e.created_at,1,10)=?
            AND e.status IN ('draft','awaiting_approval','approved','scheduled',
                             'sending','sent','sent_archive_failed')""",
            (uid,uid,today)).fetchone()[0]}


def original_agent_queue(conn,uid):
    """Same front-end contract, but populated by THIS employee's actual jobs.

    The company's shared background Orchestrator is not a separately owned
    Agent for Iris. Never misattribute a global run or expose Alex's work.
    """
    _verified(conn,uid)
    progress=_intake_progress(conn,uid)
    own=conn.execute("""SELECT j.id,j.customer_id,j.status,j.due_at,
             j.last_error,j.updated_at,c.name AS customer_name
        FROM crm_intake_research_jobs j
        JOIN crm_customer_intake i ON i.id=j.intake_id
        JOIN customers c ON c.id=j.customer_id
        WHERE i.owner_user_id=? AND c.owner_user_id=?
          AND i.status='created_hold'
        ORDER BY j.updated_at DESC,j.id DESC LIMIT 150""",(uid,uid)).fetchall()
    auto=[]
    for row in own:
        r=dict(row)
        item={"source_ref":r["id"],"customer_id":r["customer_id"],
            "company_name":r["customer_name"],"customer_name":r["customer_name"]}
        if r["status"] in ("pending","retry","running"):
            auto.append({**item,"state":"deep_research",
                "next_action":"CRM 后台排队研究；尚未取得可直接发件的授权"})
        # Research 'needs_human' is a technical evidence hold, not an
        # immediate human action. Never turn 23 stalled investigations into
        # 23 false "you must do this" tasks.
    mail_load=_private_mail_workload(conn,uid)
    import approval_budget_service as APPROVAL
    budget=APPROVAL.snapshot(conn,owner_user_id=uid)
    company_running=os.environ.get("CRM_ORCHESTRATOR_ENABLED")=="1"
    latest=conn.execute("""SELECT status,finished_at,started_at
        FROM worker_orchestrator_runs
        WHERE requested_by='orchestrator_background'
        ORDER BY started_at DESC,id DESC LIMIT 1""").fetchone()
    return {"ok":True,"counts":{"human":0,
        "auto":progress["queued"],"approval":mail_load["approval"],
        "review_backlog":0,"evidence_hold":progress["needs_evidence"],
        "attention":mail_load["attention"]},
        "auto":auto[:12],"human":[],
        "latest_run":None,
        "automation":{"enabled":company_running,
            "status":"company_shared_background" if company_running
                     else "company_background_disabled",
            "interval_seconds":max(60,int(os.environ.get(
                "CRM_ORCHESTRATOR_INTERVAL_SECONDS","180"))),
            "batch_limit":max(1,int(os.environ.get(
                "CRM_ORCHESTRATOR_BATCH_LIMIT","5"))),
            "approval_cap":budget["caps"]["total"],
            "approval_email_cap":budget["caps"]["email"],
            "approval_scope":budget["scope"],
            "approval_modes":budget.get("modes"),
            "last_background_status":latest["status"] if latest else None,
            "last_background_at":(
                (latest["finished_at"] or latest["started_at"]) if latest else None),
            "scope":"shared_worker_owner_filtered_results"},
        "owner_intake_progress":progress,
        "can_trigger_run":False,
        "scope":"current_employee_real_intake_jobs_and_private_approvals"}
