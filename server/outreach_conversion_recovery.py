"""Scope-safe restoration of paused initial draft work and conversion evidence.
No model execution, QEV purchase, promotion, send or approval in this module."""
from __future__ import annotations
import json,re,collections
from db import now_str
import services as SV

ACTOR="outreach_conversion_recovery_v1"
PAUSED_REASON="AI Provider 已由操作员暂停；请在原 AI 设置中恢复后再生成草稿"

def restore_paused_initial(conn,*,limit=10,provider_ready=None):
    """Transfer only the legacy, explicitly pre-execution operator pause.
    Paid or uncertain work, manual holds, changed identity and existing
    messages are not recoverable through this migration."""
    import agent_work_service as AWS
    import task_gate_service as G
    import prospect_first_touch_v3 as FT
    import email_ai_provider as AIP
    if provider_ready is None:
        provider_ready=AIP.provider_status().get("callable") and not AIP.quota_wait_state("generate_initial_outreach_v1")
    if not provider_ready:return []
    restored=[]
    for raw in conn.execute("""SELECT g.*,t.note AS legacy_note,t.processing_state AS legacy_state
        FROM task_gates g JOIN tasks t ON t.id=g.task_id AND t.customer_id=g.customer_id
        WHERE g.status='open' AND g.gate_type='provider_failure' AND g.gate_source='agent_initial'
          AND g.attempt_count=0 AND t.status='open' AND t.task_type='human_review'
          AND COALESCE(t.processing_state,'idle')='idle'
          AND (t.lease_until IS NULL OR t.lease_until='' OR t.lease_until<=?)
        ORDER BY g.entered_at,g.id LIMIT ?""",(now_str(),max(1,min(limit,100)))).fetchall():
        g=dict(raw)
        if not G.recovery_state(g)["due"]:continue
        try:ev=json.loads(g["evidence_json"] or "{}")
        except (ValueError,TypeError):continue
        cid=g["customer_id"];pid=ev.get("candidate_id");tid=ev.get("task_id")
        if ev.get("reason")!=PAUSED_REASON or not pid or not tid:continue
        if f"agent_source=prospect:{pid}:initial-blocked" not in g["legacy_note"]:continue
        t=conn.execute("SELECT * FROM tasks WHERE id=? AND customer_id=?",(tid,cid)).fetchone()
        if not t or t["status"]!="open" or t["task_type"]!="first_touch" or t["processing_state"]!="needs_human" or t["is_send"] or t["requires_approval"]:continue
        note=str(t["note"] or "")
        if not re.search(r"(?m)^agent_source=prospect:"+re.escape(pid)+r":initial$",note) or not re.search(r"(?m)^v3_first_touch_result=provider_paused$",note):continue
        # Only pre-execution pause. A later real/uncertain receipt or an
        # existing outbox means the original disposition is no longer safe.
        if conn.execute("""SELECT 1 FROM provider_call_audit WHERE customer_id=?
            AND task_name='generate_initial_outreach_v1' AND started_at>=? LIMIT 1""",(cid,g["entered_at"])).fetchone():continue
        if FT.outboxes(conn,cid) or FT.communication(conn,cid):continue
        if len(FT.tasks(conn,cid))!=1:continue
        conn.execute("SAVEPOINT restore_provider_pause")
        try:
            changed=conn.execute("""UPDATE tasks SET is_send=1,requires_approval=1,updated_at=?
                WHERE id=? AND customer_id=? AND status='open' AND processing_state='needs_human'
                  AND is_send=0 AND requires_approval=0""",(now_str(),tid,cid)).rowcount
            if changed!=1 or not FT.state(conn,cid,task_id=tid,allow_recovery=True)["eligible"]:
                conn.execute("ROLLBACK TO restore_provider_pause");conn.execute("RELEASE restore_provider_pause");continue
            channel=re.search(r"(?m)^agent_channel=(email|whatsapp)$",note)
            if not channel:
                conn.execute("ROLLBACK TO restore_provider_pause");conn.execute("RELEASE restore_provider_pause");continue
            wid=AWS._ensure_provider_wait_task(conn,cid,pid,channel.group(1),"Legacy pre-execution operator pause lifted; original first touch retained",{"provider_attempts":0},"recommended")
            new=G.current_gate(conn,wid)
            if not new or new["gate_type"]!="provider_failure":raise RuntimeError("provider retry handoff missing")
            G.resolve_gate(conn,g["task_id"],reason="superseded by exact provider_retry handoff "+wid,actor=ACTOR)
            conn.execute("""UPDATE tasks SET status='closed',processing_state='done',done_at=?,updated_at=?,note=COALESCE(note,'')||char(10)||?
                WHERE id=? AND status='open'""",(now_str(),now_str(),"Provider pause handed off to "+wid,g["task_id"]))
            SV.log_change(conn,"tasks",tid,"provider_pause_recovery","non_send_review","approval_required_provider_retry",
                actor=ACTOR,reason="explicit pre-execution pause lifted; no new provider call",evidence={"old_gate":g["id"],"wait_task_id":wid})
            conn.execute("RELEASE restore_provider_pause")
            restored.append({"customer_id":cid,"old_gate_task":g["task_id"],"initial_task":tid,"wait_task":wid})
        except BaseException:
            conn.execute("ROLLBACK TO restore_provider_pause");conn.execute("RELEASE restore_provider_pause");raise
    return restored

def gate_candidates(preview):
    # Provider gates are owned by another executor. Manual-only sources
    # cannot reserve the global automated lane. Use the same predicate in
    # scheduler and recovery worker.
    return [x for x in preview.get("items",[]) if x.get("gate_type")!="provider_failure" and x.get("can_execute_now") is True]

def provider_candidates(conn,items,*,provider_ready=None):
    import approval_budget_service as B
    import prospect_first_touch_v3 as FT
    import email_ai_provider as AIP
    import task_gate_service as G
    if provider_ready is None:provider_ready=AIP.provider_status().get("callable") and not AIP.quota_wait_state("generate_initial_outreach_v1")
    if not provider_ready:return []
    out=[]
    for x in items:
        if x.get("state")!="provider_retry":continue
        cid=x.get("customer_id")
        t=conn.execute("SELECT * FROM tasks WHERE id=? AND customer_id=? AND status='open'",(x.get("task_id"),cid)).fetchone()
        if not t or (t["lease_until"] and t["lease_until"]>now_str()):continue
        gate=G.current_gate(conn,t["id"])
        if gate and (gate["gate_type"]!="provider_failure" or not G.recovery_state(gate).get("due")):continue
        m=re.search(r"(?m)^agent_channel=(email|whatsapp)$",str(t["note"] or ""))
        if not m or not B.check(conn,m.group(1),customer_id=cid)["allowed"]:continue
        prior=FT.tasks(conn,cid)
        if FT.outboxes(conn,cid) or FT.communication(conn,cid):continue
        if len(prior)>1 or not FT.state(conn,cid,task_id=prior[0]["id"] if prior else None,allow_recovery=True)["eligible"]:continue
        out.append(x)
    return out

def account_funnel(conn,day=None):
    """Per-account same-day counts; research is attributed by reserved
    budget owner, not reassigned candidate/customer owner."""
    import approval_budget_service as B
    import daily_acquisition_service as DAS
    import prospect_research_continuity as R
    policy=DAS.get_policy(conn);day=day or DAS.business_date(timezone=policy["timezone"])
    metrics=DAS._funnel_metrics(conn,day,policy)
    snap=R.configured_snapshot(conn,day,policy["timezone"],policy["daily_research_hard_cap"],metrics["researched"])
    from account_limit_config import accounts
    names={x["id"]:x["display_name"] for x in accounts(conn)}
    result={}
    for owner in names:

        budget=B.snapshot(conn,owner_user_id=owner)
        result[owner]={"owner_user_id":owner,"display_name":names[owner],"prospect_research":snap.get("owner_usage",{}).get(owner,0),
            "prospect_remaining":snap.get("owner_remaining",{}).get(owner,0) if snap["configured_scope"]=="per_account" else snap["remaining_slots"],"prospect_accepted_contact_events":0,
            "prospect_result_states":{},"promotions":0,"procurement_calls":0,"distinct_prospects_researched":0,
            "first_touch":0,"followup":0,"other_email":0,
            "pending_email":budget.get("owner_counts",budget["counts"])["email"],"remaining_email":budget["remaining"]["email"],"email_cap":budget["caps"]["email"],"prospect_budget_scope":snap["configured_scope"]}
    researched=collections.defaultdict(set)
    for r in conn.execute("SELECT result_json FROM agent_work_runs WHERE substr(started_at,1,10)=?",(day,)):
        try:data=json.loads(r[0] or "{}")
        except (ValueError,TypeError):continue
        for x in data.get("results",[]) if isinstance(data,dict) else []:
            i=x.get("item") or {};q=x.get("research") or {};a=result.get(i.get("research_budget_owner"))
            if a is None or q.get("action")!="research_contacts":continue
            researched[i["research_budget_owner"]].add(i.get("source_ref"))
            a["prospect_accepted_contact_events"]+=bool(q.get("accepted_contact_ids"))
            k=str(q.get("state_after") or "unknown")
            a["prospect_result_states"][k]=a["prospect_result_states"].get(k,0)+1
    for owner,ids in researched.items():result[owner]["distinct_prospects_researched"]=len(ids-{None})
    for r in conn.execute("""SELECT c.owner_user_id,count(DISTINCT p.id) n FROM prospect_candidates p
         JOIN customers c ON c.id=p.crm_customer_id
         JOIN change_log l ON l.entity='prospect_candidates' AND l.entity_id=p.id AND l.field='discovery_status' AND l.new_value='promoted_to_crm'
         WHERE substr(l.changed_at,1,10)=? GROUP BY 1""",(day,)):
        if r[0] in result:result[r[0]]["promotions"]=r[1]
    for r in conn.execute("""SELECT c.owner_user_id,count(*) FROM provider_call_audit a JOIN customers c ON c.id=a.customer_id
         WHERE a.task_name='discover_procurement_contacts_v1' AND a.status='completed' AND substr(a.started_at,1,10)=? GROUP BY 1""",(day,)):
        if r[0] in result:result[r[0]]["procurement_calls"]=r[1]
    for r in conn.execute("""SELECT COALESCE(NULLIF(e.sales_owner_user_id,''),c.owner_user_id),t.task_type,count(*)
        FROM email_outbox e JOIN customers c ON c.id=e.customer_id LEFT JOIN tasks t ON t.id=e.task_id
        WHERE substr(e.created_at,1,10)=? GROUP BY 1,2""",(day,)):
        if r[0] in result:
            kind="first_touch" if r[1]=="first_touch" else "followup" if "followup" in str(r[1] or "") else "other_email"
            result[r[0]][kind]+=r[2]
    return {"day":day,"accounts":list(result.values()),"scope":"daily event counts; promotion/procurement attributed to current owner; draft counts include held/sent; not causal cohort"}

def zero_yield_alerts(conn,report=None):
    import notification_service as N
    report=report or account_funnel(conn)
    active=[]
    for a in report["accounts"]:
        key="account-zero-first-touch:"+report["day"]+":"+a["owner_user_id"]
        blocked=a["prospect_research"]>0 and a["prospect_remaining"]==0 and a["first_touch"]==0 and a["remaining_email"]>0
        if blocked:
            row=conn.execute("SELECT is_resolved FROM crm_notifications WHERE dedupe_key=?",(key,)).fetchone()
            if not row or row[0]:
                N.upsert_notification(conn,dedupe_key=key,kind="worker_transition_loop",severity="warning",
                    title="业务账号潜客额度耗尽但首封零产出",
                    body=f'{a.get("display_name",a["owner_user_id"])}：潜客研究{a["prospect_research"]}次，首封0，待审仍有{a["remaining_email"]}个空位；核查晋升及采购证据链，不增加预算。')
            active.append(key)
        else:N.resolve_notification(conn,key)
    # Expired daily incidents no longer represent the current day's budget.
    for r in conn.execute("SELECT dedupe_key FROM crm_notifications WHERE dedupe_key LIKE 'account-zero-first-touch:%' AND is_resolved=0").fetchall():
        if r[0] not in active:N.resolve_notification(conn,r[0])
    return {"active":len(active),"accounts_checked":len(report["accounts"])}
