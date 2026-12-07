"""M6-37 original CRM admin and historical tabs, safely employee-scoped.

Every projection is read-only. Company policy is visible but not editable by
sales users; provider secrets and backup filesystem data are never returned.
Historical Luoke company knowledge excludes private contact details and
communication summaries from the former company's correspondence.
"""
from __future__ import annotations

import sqlite3
import json
import datetime as dt
from zoneinfo import ZoneInfo
from fastapi import HTTPException

import customer_knowledge_service as KB
import lanjing_country_only_policy as COUNTRY
import multi_sales_original_views_m631 as VIEWS
import multi_sales_private_channels as PRIVATE
import p1_retry_lifecycle as P1
import multi_sales_legacy_ai_guard_m706 as INBOUND_PROOF
import multi_sales_inquiry_provenance_m707 as INQUIRY_PROOF


def country_preview(conn,uid):
    VIEWS._verified(conn,uid)
    result=COUNTRY.plan(conn)
    result["can_apply"]=False
    result["scope"]="company_policy_readonly_for_employee"
    return result


def provider_readonly(conn,uid):
    VIEWS._verified(conn,uid)
    # Original front-end can render a neutral admin-only state, not secret
    # Codex binary path, API key, environment or provider prompt history.
    return {"ok":True,"admin_only":True,"can_edit":False,
            "provider":{"configured":False,"enabled":False},
            "settings":{},"provider_call_audits":[],
            "scope":"provider_configuration_not_shared_with_sales"}


def provider_efficiency(conn,uid,*,days=1):
    VIEWS._verified(conn,uid)
    days=max(1,min(int(days),90))
    since=(dt.datetime.now(ZoneInfo("Asia/Shanghai"))-
           dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    result={"ok":True,"admin_only":True,"can_edit":False,
        "period_days":days,"since":since,
        "scope":"verified_personal_inbound_provider_audit_only",
        "coverage":"执行时核验的本人调用优先按审计记录归属；"
                   "老调用仅以当前邮箱/客户凭据作受限历史估计；"
                   "不包含跨员工或其它类型 Provider 使用量",
        "token_counts_available":False,"exact_cost_available":False,
        "usage":{"calls":0,"completed":0,"failed":0,"by_task":{},
                 "attributed_at_execution":0,"legacy_current_scope":0,
                 "sample_truncated":False},
        "context_monitor":{"monitored_calls":0,"warning_counts":{}},
        "provider_receipts":{"by_status":{}}}
    import database_access as DB_ACCESS
    if not DB_ACCESS.table_exists(conn,"provider_call_audit"):
        return result
    # The Provider audit is not tied to a CRM user. Never assign company-wide
    # or historical task charges based on today's customer owner alone.
    # Show only the narrow, physically verified inbound-email subset and
    # explicitly label these as recorded *attempts*, not billed tokens.
    rows=conn.execute("""SELECT p.inbound_id,p.task_name,p.status,
                                 p.jev_policy_json
        FROM provider_call_audit p
        JOIN email_inbound i ON i.id=p.inbound_id
        WHERE p.task_name IN
             ('analyze_customer_reply_v1','classify_inbound_inquiry_v1')
          AND p.started_at>=?
        ORDER BY p.started_at DESC,p.id DESC LIMIT 5001""",
        (since,)).fetchall()
    result["usage"]["sample_truncated"]=len(rows)>5000
    proven={}
    for row in rows[:5000]:
        iid=row["inbound_id"]
        key=(iid,row["task_name"])
        try:
            persisted=json.loads(row["jev_policy_json"] or "{}")
            provenance=(persisted.get("_execution_attribution")
                        if isinstance(persisted,dict) else None)
        except (TypeError,ValueError):
            provenance=None
        if isinstance(provenance,dict):
            valid=bool(
                provenance.get("status")=="backend_verified_at_invocation" and
                provenance.get("actor_user_id")==uid and
                provenance.get("inbound_id")==iid and
                provenance.get("trigger") in (
                    "authenticated_manual_reply",
                    "authenticated_employee_reply",
                    "background_reply_worker",
                    "background_clarification_worker",
                    "inquiry_intake_workflow"))
            source_kind="attributed_at_execution"
        else:
            # Pre-M709 rows have no authenticated execution actor. They
            # remain *estimates* based on physical mailbox ownership TODAY,
            # not historical assertions about who actually made the call.
            source_kind="legacy_current_scope"
            if key not in proven:
                try:
                    if row["task_name"]=="classify_inbound_inquiry_v1":
                        check=INQUIRY_PROOF.verify(
                            conn,iid,allow_applied=True)
                        valid=check["owner_user_id"]==uid
                    else:
                        INBOUND_PROOF.authorized_inbound(
                            conn,uid,iid,allow_ignored=True)
                        valid=True
                    proven[key]=valid
                except (HTTPException,INQUIRY_PROOF.InquiryProvenanceError):
                    proven[key]=False
            valid=proven[key]
        if not valid:
            continue
        usage=result["usage"]
        usage[source_kind]+=1
        usage["calls"]+=1
        status="completed" if row["status"]=="completed" else "failed"
        usage[status]+=1
        task=usage["by_task"].setdefault(row["task_name"],{
            "calls":0,"completed":0,"failed":0})
        task["calls"]+=1
        task[status]+=1
    return result


def backups(conn,uid):
    VIEWS._verified(conn,uid)
    return {"ok":True,"admin_only":True,"can_backup":False,
            "count":0,"items":[],"dir":"（管理员专用）",
            "scope":"database_backups_administrator_only"}


def p1_history(conn,uid,*,q="",phase="",source_kind="",status="",risk_code="",customer_id="",limit=200):
    VIEWS._verified(conn,uid)
    if source_kind not in ("","email","whatsapp") or len(q)>160:
        raise ValueError("Invalid P1 history filter")
    # WhatsApp provenance for Iris is not yet independently verified: a
    # task assigned to Iris does not prove it came from her WA identity.
    if source_kind=="whatsapp":
        return {"ok":True,"items":[],"total":0,"phase_counts":{},
                "scope":"verified_personal_email_p1_only"}
    where,args=PRIVATE.email_row(conn,uid,"o","email_outbox")
    cid_filter=str(customer_id or "").strip()
    sql="""SELECT t.id,t.customer_id,t.status,t.action,
        t.created_at,t.updated_at,t.done_at,c.name AS customer_name,c.country
        FROM tasks t JOIN customers c ON c.id=t.customer_id
        WHERE t.note LIKE '【系统高风险异常待处理】%'"""
    sql_args=[]
    if cid_filter:
        sql+=" AND t.customer_id=?"
        sql_args.append(cid_filter)
    sql+=" ORDER BY t.created_at DESC,t.id DESC LIMIT ?"
    sql_args.append(max(1,min(int(limit),500))*3)
    rows=conn.execute(sql,tuple(sql_args)).fetchall()
    items=[]
    for rec in rows:
        item=dict(rec)
        chain=P1.chain(conn,item["id"])
        if chain.get("source_kind")!="email" or not chain.get("source_ref_id"):
            continue
        own=conn.execute("SELECT 1 FROM email_outbox o WHERE o.id=? AND o.customer_id=? AND "+where,
            (chain["source_ref_id"],item["customer_id"],*args)).fetchone()
        if not own:continue
        if phase and phase!=chain.get("phase"):continue
        if status and status!=item["status"]:continue
        if risk_code and risk_code!=chain.get("risk_code"):continue
        needle=q.strip().casefold()
        if needle and not any(needle in str(v or "").casefold() for v in (
                item.get("id"),item.get("customer_name"),item.get("action"),
                chain.get("issue_key"),chain.get("risk_reason"))):continue
        item["chain"]=chain
        items.append(item)
        if len(items)>=max(1,min(int(limit),500)):break
    counts={}
    for item in items:
        key=item["chain"].get("phase") or "unknown"
        counts[key]=counts.get(key,0)+1
    return {"ok":True,"items":items,"total":len(items),
            "phase_counts":counts,"scope":"verified_personal_email_p1_only"}


def knowledge_overview(conn,uid):
    VIEWS._verified(conn,uid)
    company_total=conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
    try:
        status=KB.status()
        counts=status["counts"]
        ready=True
    except KB.KnowledgeQueryError:
        counts={};ready=False
    return {"ok":True,
      "active_company":{"company_id":"LANJING",
                        "business_counts":{"customers":company_total},
                        "outbound_enabled":False,
                        "operational_status":"employee_outbound_disabled"},
      "historical_company":{"company_id":"LUOKE","frozen":True,
                            "mode":"readonly_archive"},
      "shared_knowledge":{"counts":{
          "shared_customer_identity":counts.get("customer_identity",0),
          "shared_contact_reference":counts.get("contact_identity",0),
          "luoke_evidence_pointer":counts.get("knowledge_evidence",0),
          "contact_restrictions":counts.get("contact_restrictions",0)}},
      "historical_knowledge_ready":ready,
      "scope":"historical_company_identity_and_aggregate_counts_only"}


def knowledge_search(conn,uid,q="",limit=25):
    VIEWS._verified(conn,uid)
    if len(q)>150:raise ValueError("Knowledge query too long")
    if len(q.strip())<2:return {"ok":True,"query":q,"items":[],"total_matches":0}
    try:raw=KB.search_companies(q,limit=max(1,min(int(limit),25)))
    except KB.KnowledgeQueryError:
        return {"ok":True,"query":q,"items":[],"total_matches":0,
                "historical_knowledge_ready":False}
    rows=[]
    for r in raw["matches"]:
        rows.append({"legacy_customer_id":r["legacy_customer_id"],
          "company_name":r["name"],"domain":r.get("domain"),
          "country":r.get("country"),"legacy_status_only":"历史公司资料",
          "contact_count":0,"evidence_count":0,
          "historical_do_not_contact_flags":0,
          "historical_manual_review_flags":0})
    return {"ok":True,"items":rows,"total_matches":raw["total_matches"],
            "scope":"historical_identity_only_without_private_correspondence"}


def knowledge_detail(conn,uid,legacy_id:str,max_evidence=25):
    VIEWS._verified(conn,uid)
    try:record=KB.history(legacy_id,max_evidence=max(1,min(int(max_evidence),40)))
    except KB.KnowledgeQueryError as exc:raise ValueError(str(exc)) from exc
    company=record["company"]
    return {"ok":True,"historical_company":"LUOKE",
       "active_company":"LANJING",
       "shared_identity":{"legacy_customer_id":company["legacy_customer_id"],
         "company_name":company["name"],"domain":company["domain"],
         "country":company["country"],"customer_type":company["customer_type"]},
       "historical_luoke":{"old_stage_only":"仅供历史识别",
                           "excluded":record["historical_only"]["excluded"]},
       "lanjing_new_relation":{"state":"not_contacted",
          "outbound_count":0,"quote_count":0,"sample_count":0},
       "historical_contacts":[],"historical_evidence":[],
       "contact_restrictions":[{
           "severity":r.get("severity"),"category":r.get("category"),
           "reason_excerpt":"历史限制需由管理员核验后另行处理",
           "source_record_id":""} for r in record["restrictions"]][:30],
       "first_touch_required":True,"old_business_progress_inherited":False,
       "scope":"historical_company_identity_and_restriction_categories_only"}
