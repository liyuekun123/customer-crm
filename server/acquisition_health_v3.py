"""V3-12: bounded, read-only diagnosis; reconcile only durable notifications.
Existing SLO/idle recovery and first-touch recovery own business actions.
"""
from collections import Counter,defaultdict
import datetime as dt
import json
from zoneinfo import ZoneInfo
import notification_service as NS
import acquisition_cohort_v3 as COHORT

VERSION="acquisition-health-v3"
PREFIX="acquisition-health-v3:"
PUSH_KIND="acquisition_v3_health_attention"
COOLDOWN=dt.timedelta(hours=2)
def stamp(v):return COHORT.stamp(v)
def obj(v):
    try:
        x=json.loads(v or "{}");return x if isinstance(x,dict) else {}
    except (ValueError,TypeError):return {}
def fmt(t):return t.strftime("%Y-%m-%d %H:%M:%S")
def inspect(conn,*,daily=None,runtime=None,current=None):
    now=stamp(current) if current is not None else dt.datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    if not now:raise ValueError("invalid observation time")
    daily=daily or {};runtime=runtime or {}
    decision=daily.get("decision") or {};inv=daily.get("inventory") or {};metrics=daily.get("metrics") or {}
    budget=daily.get("research_budget_continuity") or {};policy=daily.get("policy") or {}
    day=now.date().isoformat();fresh=daily.get("business_date")==day
    issues=[];waiting=[]
    def issue(root,title,body,details,*,human=False,recovery="existing_slo_or_inventory"):
        issues.append({"root":root,"dedupe_key":PREFIX+root,"title":title,"body":body,
            "details":details,"human":human,"recovery_owner":recovery})
    # Exact same input fingerprint and work state, not just same company.
    # Ignore recorded skips and recovery waits; provider failures are separately
    # handled by the existing provider/supervisor alert path.
    repeats=Counter();attempts=0
    for r in conn.execute("""SELECT result_json FROM agent_work_runs
        WHERE actor='daily_acquisition' AND status IN ('completed','completed_with_errors')
        AND started_at>=? AND started_at<=? ORDER BY started_at DESC LIMIT 120""",(fmt(now-dt.timedelta(hours=6)),fmt(now))):
        for v in obj(r[0]).get("results") or []:
            if not isinstance(v,dict) or v.get("inventory_skipped"):continue
            item=v.get("item") or {};cid=item.get("source_ref");fp=item.get("inventory_fingerprint");state=item.get("state")
            if not cid or not fp or state not in {"contacts","deep_research","cached_channel_verification","review_triage"}:continue
            if v.get("waiting") or v.get("error") or v.get("needs_human") or v.get("provider_retry") or v.get("status") in {"waiting","error","needs_human","skipped","provider_retry"}:continue
            attempts+=1;repeats[(cid,state,fp)]+=1
    repeat_keys=[{"candidate_id":k[0],"state":k[1],"attempts":n} for k,n in repeats.items() if n>=3]
    if repeat_keys:
        issue("unchanged_research_loop","获客研究重复处理","同一候选、研究阶段和输入指纹在6小时内重复执行至少3次。保留原库存幂等与重试限制。",{"groups":len(repeat_keys),"examples":repeat_keys[:10]},human=True,recovery="inventory_fingerprint_guard")
    cycles=[]
    import orchestrator_log_codec as LOG_CODEC
    for row in conn.execute("""SELECT s.result_json FROM worker_orchestrator_steps s JOIN worker_orchestrator_runs r ON r.id=s.run_id
        WHERE s.step_name='daily_acquisition' AND s.status='completed' AND r.requested_by='orchestrator_background'
        AND s.started_at>=? AND s.started_at<=? ORDER BY s.started_at DESC LIMIT 6""",(fmt(now-dt.timedelta(hours=3)),fmt(now))):
        raw_step = row[0]
        try:
            raw_step = LOG_CODEC.decode_step("daily_acquisition", raw_step, conn=conn)
        except Exception:
            pass
        cycles.append(obj(raw_step))
    def starved(x):
        b=x.get("p3_budget") or {}
        return bool(b.get("enabled") and b.get("selected") and not b.get("executed")
                    and any(r.get("reason")=="soft_time_budget" for r in b.get("deferred") or []))
    if len(cycles)>=3 and all(starved(x) for x in cycles[:3]):
        issue("optional_module_starvation","获客补证模块持续得不到执行机会","连续3轮已选择可选模块但全部因时间预算延期；正常研究配额耗尽不是此故障的解释。",{"cycles":3},human=True,recovery="scheduler_optional_budget")
    def locked(x):
        r=(x.get("supply_alerts") or {}).get("source_roi_observation") or {}
        return "database is locked" in str(r.get("error") or "").lower()
    if len(cycles)>=3 and all(locked(x) for x in cycles[:3]):
        issue("source_roi_lock_contention","来源统计持续锁竞争","连续3轮来源 ROI 观察写入遇到数据库锁竞争；不将旧快照当作新数据。",{"cycles":3},human=True,recovery="source_roi_snapshot_writer")
    # Promotion guard and selector counts have the same denominator.
    ready=inv.get("promotion_guard_ready")
    if fresh and ready is not None and int(ready)>int(inv.get("promotable_backlog") or 0):
        issue("promotion_selector_gap","晋级校验与执行队列不一致","已有满足当前晋级 Guard 的候选未进入执行队列；不降低证据要求。",{"guard_ready":int(ready),"queued":int(inv.get("promotable_backlog") or 0)},human=True,recovery="promotion_selector")
    # Read material outcome, not a successful provider exit or an updated_at.
    y=daily.get("research_yield_health") or {}
    if fresh and int(y.get("attempted") or 0)>=10 and int(budget.get("budget_consumed") or 0)>=int(budget.get("hard_cap") or 50) and not any(int(metrics.get(k) or 0)>0 for k in ("qualified","promoted","first_touch_drafts")):
        issue("research_conversion_gap","研究额度消耗但未形成开发产出","研究额度已用完且尚无合格、晋级或首封产出；缓存联系核验不等于新增商业成果。",{"attempted":y.get("attempted"),"cached_events":budget.get("cached_contact_verification_events",0),"qualified":0},human=False,recovery="existing_slo_research")
    if fresh and y.get("alert"):
        issue("research_without_evidence","潜客研究未产生有效证据","当日研究已尝试多个候选但有效研究产出为零。既有 SLO 负责按证据缺口调整，不重置额度。",{"attempted":y.get("attempted"),"productive":y.get("productive")},recovery="existing_slo_research")
    # Distinguish the cap from genuinely unused capacity, and use a real
    # eligible inventory and current lane; don't alert on intended pauses.
    remaining=budget.get("remaining_slots")
    blocked=decision.get("stop_reason")
    runtime_ok=runtime.get("background_enabled") is True and runtime.get("background_running") is True
    allowed=fresh and policy.get("enabled") is True and daily.get("execution_enabled") is True and runtime_ok
    active=conn.execute("SELECT COUNT(*) FROM discovery_runs WHERE status IN ('pending','running')").fetchone()[0]
    if remaining==0:waiting.append("research_cap_reached")
    if blocked:waiting.append(str(blocked))
    if blocked or remaining==0:
        for k in ("promotable_backlog","first_touch_backlog"):
            if int(inv.get(k) or 0)>0:waiting.append(k+":blocked")
    dayrow=conn.execute("SELECT * FROM acquisition_daily_runs WHERE business_date=? AND timezone='Asia/Shanghai'",(day,)).fetchone()
    # Use actual persisted recent work, not an absence of a report.
    cutoff=fmt(now-COOLDOWN)
    recent=conn.execute("SELECT COUNT(*) FROM agent_work_runs WHERE actor='daily_acquisition' AND started_at>=? AND started_at<=?",(cutoff,fmt(now))).fetchone()[0]
    if allowed and dayrow and now.hour>=12 and remaining is not None and int(remaining)>0 and int(inv.get("research_backlog") or 0)>0 and decision.get("next_lane")=="research" and not active and not recent and not blocked:
        started=stamp(dayrow["started_at"])
        if started and now-started>=COOLDOWN:
            issue("unused_research_capacity","研究额度闲置","存在可执行研究库存且额度未耗尽，最近两小时未启动常规研究。仅交由现有 idle recovery 按安全门槛恢复。",{"remaining":remaining,"research_backlog":inv["research_backlog"]},recovery="idle_recovery")
    # Promotion and first-touch alerts only for eligible actionable backlog,
    # not normal human review, held category research, or approval caps.
    if allowed and dayrow and now.hour>=16:
        for root,key,metric,target,title in (
          ("promotion_backlog","promotable_backlog","promoted","daily_promoted_target","潜客晋级积压"),
          ("first_touch_backlog","first_touch_backlog","first_touch_drafts","daily_first_touch_draft_target","首封开发信积压")):
            n=int(inv.get(key) or 0)
            if root=="first_touch_backlog" and not (daily.get("acquisition_capacity") or {}).get("email_first_touch_allowed"):
                if n:waiting.append("first_touch_capacity_or_approval_wait")
                continue
            deficit=int((daily.get("deficits") or {}).get(metric) or 0)
            if n>=3 and deficit>0 and int(metrics.get(metric) or 0)==0 and not active and not blocked:
                issue(root,title,"当前有可执行库存但截至检查点当日该阶段产出为零。沿用现有晋级/首封选择器与审批规则。",{"executable":n,"deficit":deficit},recovery="existing_daily_acquisition")
    # Uncertain first-touch claims: do not re-run a lost Provider response.
    stale=conn.execute("""SELECT COUNT(*) FROM tasks WHERE status='open'
        AND note LIKE ?
        AND processing_state='prospect_draft_running' AND updated_at<?""",
        ("agent_source=prospect:%:initial\n%", fmt(now-dt.timedelta(minutes=20)))).fetchone()[0]
    if stale:
        issue("uncertain_first_touch_claim","首封任务生成结果不确定","首封生成占用已超过20分钟，既有 V3-08 恢复流程只允许隔离，不自动重放。",{"stale_claims":stale},human=True,recovery="v3_first_touch_retire_stale")
    # Three consecutive prior target-bearing calendar days, no actual
    # qualification/promotion/draft (not absence of search or attempted work).
    hist=[dict(r) for r in conn.execute("""SELECT business_date,target_qualified,target_promoted,target_first_touch_drafts,
         actual_qualified,actual_promoted,actual_first_touch_drafts FROM acquisition_daily_runs
         WHERE timezone='Asia/Shanghai' AND business_date<? ORDER BY business_date DESC LIMIT 3""",(day,))]
    zero=len(hist)==3 and all(any(int(r[k] or 0)>0 for k in ("target_qualified","target_promoted","target_first_touch_drafts")) and
      not any(int(r[k] or 0)>0 for k in ("actual_qualified","actual_promoted","actual_first_touch_drafts")) for r in hist)
    consecutive=zero and all((dt.date.fromisoformat(hist[i]["business_date"])-dt.date.fromisoformat(hist[i+1]["business_date"])).days==1 for i in (0,1))
    if consecutive and fresh and not any(int(metrics.get(k) or 0)>0 for k in ("qualified","promoted","first_touch_drafts")):
        issue("consecutive_zero_conversion","连续三日获客无有效转化产出","最近三个有目标的连续日没有合格、晋级或首封草稿；当前日也未见这些产出。需区分研究与商业漏斗瓶颈。",{"days":[r["business_date"] for r in hist]},human=True,recovery="human_root_cause_review")
    return {"version":VERSION,"checked_at":fmt(now),"business_date":day,"status":"attention" if issues else "waiting" if waiting else "healthy" if allowed else "not_evaluable",
        "issues":issues,"waiting":sorted(set(waiting)),"snapshot_current":fresh,"runtime_evaluable":runtime_ok,
        "metrics":{"unchanged_input_attempts":attempts,"repeated_groups":len(repeat_keys),"research_remaining":remaining,"active_discovery":active},
        "read_only":True,"no_new_worker":True,"no_budget_reset":True,"no_outbound":True}

def reconcile(conn,*,daily,runtime,current=None):
    out=inspect(conn,daily=daily,runtime=runtime,current=current)
    if not out["snapshot_current"]:return {**out,"notifications":{"skipped":"stale_snapshot"}}
    keys=set();opened=0;resolved=0;cooldown=0
    now=stamp(out["checked_at"])
    for i in out["issues"]:
        key=i["dedupe_key"];keys.add(key)
        old=conn.execute("SELECT is_resolved,resolved_at FROM crm_notifications WHERE dedupe_key=?",(key,)).fetchone()
        if old and not old["is_resolved"]:continue
        if old and stamp(old["resolved_at"]) and dt.timedelta(0)<=now-stamp(old["resolved_at"])<COOLDOWN:
            cooldown+=1;continue
        NS.upsert_notification(conn,dedupe_key=key,kind=PUSH_KIND if i["human"] else "acquisition_v3_health",
            severity="error" if i["human"] else "warning",title=i["title"],body=i["body"])
        opened+=1
    # A disabled/unknown runtime is not evidence of recovery. Keep the last
    # active notification until an authoritative healthy observation.
    if out["runtime_evaluable"]:
        for r in conn.execute("SELECT dedupe_key FROM crm_notifications WHERE is_resolved=0 AND dedupe_key LIKE ?",(PREFIX+"%",)).fetchall():
            if r[0] not in keys and (not out["waiting"] or r[0] in {PREFIX+"optional_module_starvation",PREFIX+"source_roi_lock_contention",PREFIX+"promotion_selector_gap"}):resolved+=int(NS.resolve_notification(conn,r[0]))
    return {**out,"notifications":{"opened":opened,"resolved":resolved,"active_roots":len(keys),"cooldown_suppressed":cooldown},
        "recovery":{"executed_here":False,"owner":"existing SLO / idle recovery / V3-08","attempt_is_not_success":True}}

def push_evidence(conn):
    # Service acceptance, not proof of device display/read. No endpoint or
    # subscription secrets are exposed.
    counts={r[0]:r[1] for r in conn.execute("""SELECT d.status,COUNT(*) FROM web_push_deliveries d
        JOIN web_push_alert_state a ON a.source_key=d.source_key
        JOIN crm_notifications n ON n.id=a.source_ref
        WHERE n.dedupe_key LIKE ? GROUP BY d.status""",(PREFIX+"%",))}
    latest=conn.execute("""SELECT MAX(d.sent_at) FROM web_push_deliveries d JOIN web_push_alert_state a ON a.source_key=d.source_key
        JOIN crm_notifications n ON n.id=a.source_ref WHERE n.dedupe_key LIKE ? AND d.status='sent'""",(PREFIX+"%",)).fetchone()[0]
    history=conn.execute("SELECT COUNT(*),MAX(sent_at) FROM web_push_deliveries WHERE status='sent'").fetchone()
    return {"historical_transport_acceptances":history[0],"historical_latest_accepted_at":history[1],"delivery_status_counts":counts,"latest_transport_accepted_at":latest,
        "enabled_subscriptions":conn.execute("SELECT COUNT(*) FROM web_push_subscriptions WHERE enabled=1").fetchone()[0],
        "device_display_confirmed":False,"note":"sent means push transport accepted, not device display"}
