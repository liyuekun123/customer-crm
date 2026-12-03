"""P0 incident detection for stalled CRM scheduling and wasted AI work.

Notification-only: never claims a task, invokes Provider, changes an outbox,
approves, schedules or sends. Stable aggregate keys prevent one push per buyer.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from collections import Counter

import notification_service as NS
import provider_efficiency_guard as EFFICIENCY
import prospect_research_v2_worker as BUSINESS_RESEARCH

VERSION = "scheduler-incident-watchdog-v1"
FOLLOWUP_KEY = "scheduler-incident:followup-stuck"
PROVIDER_KEY = "scheduler-incident:provider-failure-burst"
COPY_KEY = "scheduler-incident:ai-zero-yield"
RESEARCH_STALL_KEY = "scheduler-incident:prospect-research-stalled"
RESEARCH_ZERO_KEY = "scheduler-incident:prospect-research-zero-yield"
RESEARCH_DISPATCH_KEY = "scheduler-incident:prospect-research-dispatch-gap"
RESEARCH_LEDGER_KEY = "scheduler-incident:prospect-research-ledger-gap"
FOLLOWUP_AGE_HOURS = 12
FOLLOWUP_RETRY_THRESHOLD = 3
PROVIDER_WINDOW_MINUTES = 60
COPY_WINDOW_MINUTES = 120
BURST_THRESHOLD = 3
RESEARCH_DISPATCH_WINDOW_MINUTES = 20


def _fmt(value: dt.datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _active_notice(conn, key: str) -> bool:
    row = conn.execute(
        "SELECT is_resolved FROM crm_notifications WHERE dedupe_key=?", (key,)
    ).fetchone()
    return bool(row and not row["is_resolved"])


def _open_once(conn, *, key: str, kind: str, title: str, body: str) -> bool:
    if _active_notice(conn, key):
        return False
    NS.upsert_notification(
        conn, dedupe_key=key, kind=kind, severity="error",
        title=title, body=body,
    )
    return True


def _reason_family(raw: str) -> str:
    value = str(raw or "").casefold()
    if "usage limit" in value or "quota" in value or "circuit paused" in value:
        return "quota_or_circuit"
    if "timeout" in value or "timed out" in value:
        return "timeout"
    if "connection" in value or "network" in value:
        return "connection"
    if "asserted_unverified_customer_demand" in value:
        return "unsupported_buyer_claim"
    if "unknown_product" in value or "unapproved_focus_grade" in value:
        return "product_evidence"
    if "risk_flags" in value:
        return "copy_safety_rejection"
    if "signature" in value or "identity" in value:
        return "sender_identity"
    if "writererror" in value or "json" in value:
        return "writer_output"
    return "other_failure"


def _followup_stuck(conn, now: dt.datetime) -> dict:
    threshold = _fmt(now - dt.timedelta(hours=FOLLOWUP_AGE_HOURS))
    rows = conn.execute(
        """SELECT t.id,t.due_date,t.attempt_index,t.next_worker_at
           FROM tasks t
           WHERE t.task_type='lanjing_development_followup'
             AND t.status='open'
             AND t.processing_state='awaiting_sent_followup_review'
             AND t.attempt_index>=?
             AND t.due_date<=?
             AND NOT EXISTS (
                 SELECT 1 FROM email_outbox e
                 WHERE e.task_id=t.id
                   AND e.status IN ('draft','awaiting_approval','approved',
                                    'scheduled','sending','sent')
             )
           ORDER BY t.due_date,t.id LIMIT 100""",
        (FOLLOWUP_RETRY_THRESHOLD, threshold),
    ).fetchall()
    if not rows:
        return {"count": 0, "opened": False,
                "resolved": NS.resolve_notification(conn, FOLLOWUP_KEY)}
    reasons = Counter()
    import database_access as DB_ACCESS
    audit_order = DB_ACCESS.sql_for(
        conn, sqlite="ORDER BY changed_at DESC,rowid DESC LIMIT 1",
        pg="ORDER BY changed_at DESC,id DESC LIMIT 1",
    )
    for row in rows:
        audit = conn.execute(
            f"""SELECT evidence_json,reason FROM change_log
               WHERE entity='tasks' AND entity_id=?
                 AND actor='lanjing_followup_draft_worker'
               {audit_order}""", (row["id"],)
        ).fetchone()
        if audit:
            import json
            try:
                reason = str(json.loads(audit["evidence_json"] or "{}").get(
                    "reason_code") or "unclassified")
            except (ValueError, TypeError):
                reason = "unclassified"
            reasons[_reason_family(reason)] += 1
        else:
            reasons["historical_retry_without_reason"] += 1
    sample = ", ".join(row["id"] for row in rows[:6])
    reason_summary = ", ".join(
        f"{name} {count}" for name, count in reasons.most_common(3)
    )
    title=f"P0 · {len(rows)} 个存量跟进任务重复失败"
    body=(f"{len(rows)} 个已到期跟进任务至少重试 {FOLLOWUP_RETRY_THRESHOLD} 次"
          f"仍没有审核草稿；最早到期 {rows[0]['due_date']}。"
          f"原因：{reason_summary}。示例任务：{sample}。"
          "系统不会自动批准或发送，须检查写作前校验与任务冷却。")
    # An active aggregate incident must show its CURRENT cohort/reasons.
    # Update in place without incrementing occurrence_count or re-sending a
    # P0 push on every scheduler tick.
    if _active_notice(conn,FOLLOWUP_KEY):
        conn.execute(
            """UPDATE crm_notifications SET title=?,body=?,updated_at=?
               WHERE dedupe_key=? AND is_resolved=0
                 AND (title<>? OR body<>?)""",
            (title,body,_fmt(now),FOLLOWUP_KEY,title,body),
        )
        opened=False
    else:
        opened = _open_once(
            conn,key=FOLLOWUP_KEY,kind="scheduler_followup_stuck",
            title=title,body=body,
        )
    return {"count": len(rows), "opened": opened, "resolved": False,
            "reason_counts": dict(reasons)}


def _provider_failure_burst(conn, now: dt.datetime) -> dict:
    cutoff = _fmt(now - dt.timedelta(minutes=PROVIDER_WINDOW_MINUTES))
    rows = [r for r in EFFICIENCY.audit_rows(conn,since=cutoff) if r["status"]=="failed"][:500]
    if len(rows) >= BURST_THRESHOLD:
        families = Counter(_reason_family(row["error"]) for row in rows)
        routes = Counter(str(row["task_name"] or "unknown")[:60] for row in rows)
        opened = _open_once(
            conn, key=PROVIDER_KEY, kind="scheduler_ai_failure_burst",
            title=f"P0 · AI Provider 在一小时内失败 {len(rows)} 次",
            body=(f"最近 {PROVIDER_WINDOW_MINUTES} 分钟 AI Provider 失败"
                  f" {len(rows)} 次；主要类型 {families.most_common(3)}；"
                  f"调用入口 {routes.most_common(3)}。"
                  "请检查额度、服务连接及重试策略，避免无效调用继续消耗资源。"),
        )
        return {"failures": len(rows), "opened": opened, "resolved": False}
    # A later successful Provider invocation proves the shared dependency
    # recovered. Quiet time alone does not prove the failure was repaired.
    recovered = False
    if _active_notice(conn, PROVIDER_KEY):
        notice = conn.execute(
            "SELECT last_occurred_at FROM crm_notifications WHERE dedupe_key=?",
            (PROVIDER_KEY,),
        ).fetchone()
        recent_success = any(r["status"]=="completed" and r["started_at"]>notice["last_occurred_at"]
            and r["receipt_source"] not in ("cached","recovered","deduplicated_no_call")
            for r in EFFICIENCY.audit_rows(conn,since=notice["last_occurred_at"]))
        if recent_success and not rows:
            recovered = NS.resolve_notification(conn, PROVIDER_KEY)
    return {"failures": len(rows), "opened": False, "resolved": recovered}


def _ai_zero_yield(conn, now: dt.datetime) -> dict:
    # Some installations have not reached the first Provider copy attempt.
    # The table is lazily created by the Provider efficiency guard.
    import database_access as DB_ACCESS
    if not DB_ACCESS.table_exists(conn, "provider_copy_yield"):
        return {"affected_customers": 0, "chronic": 0,
                "opened": False, "resolved": False}
    cutoff = _fmt(now - dt.timedelta(minutes=COPY_WINDOW_MINUTES))
    rows = conn.execute(
        """SELECT p.customer_id,p.task_name,p.reason,p.attempt_count,
                  p.rejected_count,p.last_attempt_at
           FROM provider_copy_yield p
           WHERE p.last_attempt_at>=?
             AND p.last_outcome IN
               ('provider_copy_rejected','provider_error','approval_policy')
             AND p.drafted_count=0
             AND NOT EXISTS (
               SELECT 1 FROM email_outbox e
               WHERE e.customer_id=p.customer_id AND e.created_at>=?
                 AND e.status IN ('draft','awaiting_approval','approved',
                                  'scheduled','sending','sent')
             )
           ORDER BY p.last_attempt_at DESC LIMIT 200""",
        (cutoff, cutoff),
    ).fetchall()
    unique_customers = len({row["customer_id"] for row in rows})
    chronic = sum(
        1 for row in rows
        if int(row["attempt_count"] or 0)>=5
        and int(row["rejected_count"] or 0)>=2
    )
    if unique_customers >= BURST_THRESHOLD or chronic:
        reasons = Counter(_reason_family(row["reason"]) for row in rows)
        opened = _open_once(
            conn, key=COPY_KEY, kind="scheduler_ai_zero_yield",
            title=f"P0 · AI 调用持续无有效邮件产出（{unique_customers} 家）",
            body=(f"最近 {COPY_WINDOW_MINUTES} 分钟内 {unique_customers} 家客户的"
                  f" AI 文案被拒或异常，未见对应审核草稿；"
                  f"原因分布：{reasons.most_common(4)}。"
                  "请检查事实校验、模型输出与 Provider 成本，勿自动补发。"),
        )
        return {"affected_customers": unique_customers, "chronic": chronic,
                "opened": opened, "resolved": False}
    # Resolve only after a new real AI-authored review draft is present.
    recovered = False
    if _active_notice(conn, COPY_KEY):
        notice = conn.execute(
            "SELECT last_occurred_at FROM crm_notifications WHERE dedupe_key=?",
            (COPY_KEY,),
        ).fetchone()
        success = conn.execute(
            """SELECT 1 FROM email_outbox
               WHERE created_at>? AND ai_provider IS NOT NULL
                 AND status IN ('draft','awaiting_approval','approved',
                                'scheduled','sending','sent')
               LIMIT 1""", (notice["last_occurred_at"],)
        ).fetchone()
        if success and not rows:
            recovered = NS.resolve_notification(conn, COPY_KEY)
    return {"affected_customers": unique_customers, "chronic": chronic,
            "opened": False, "resolved": recovered}


def _prospect_research_health(conn, now: dt.datetime) -> dict:
    """Only active V2 lane can be stalled; no alert for an intentional OFF flag.

    Read-only inspection of research tasks; notification activation is the
    sole write. No provider replays, task reclaims or customer state changes.
    """
    if not BUSINESS_RESEARCH._enabled():
        return {'enabled':False,'stalled':0,'no_value':0}
    stale_before = _fmt(now-dt.timedelta(hours=24))
    rows = [dict(x) for x in conn.execute(
        """SELECT t.id,t.processing_state,t.due_date,t.updated_at,t.attempt_index,
                  t.note FROM tasks t JOIN customers c ON c.id=t.customer_id
           WHERE t.status='open' AND t.task_type='prospect_business_research_v2'
             AND c.source_primary='Prospect Discovery' AND c.excluded=0
           ORDER BY t.updated_at DESC LIMIT 500""")]
    stalled = [x for x in rows if
               (x['processing_state']=='research_running'
                and str(x['updated_at'] or '') < _fmt(now-dt.timedelta(minutes=20)))
               or (x['processing_state'] in ('research_due','research_retry_due')
                   and str(x['due_date'] or '') <= stale_before[:10]
                   and str(x['updated_at'] or '') < stale_before)]
    chronic = []
    ledger_gaps = []
    for x in rows:
        try:
            note=json.loads(x['note'] or '{}')
        except (TypeError,ValueError):
            note={}
        if not isinstance(note,dict):
            note={}
        if note.get('version')!='prospect-owner-research-v2':
            continue
        ledger=note.get('ledger') or {}
        if (note.get('last_round_verified_first_party_evidence',note.get('verified_first_party_evidence'))
                and ledger.get('linked')
                and int(ledger.get('inserted') or 0)==0
                and int(ledger.get('duplicates') or 0)==0
                and not note.get('saved_evidence_replay_v2')):
            ledger_gaps.append(x)
        if (x['processing_state']=='needs_human'
                and int(note.get('zero_value_streak') or 0)>=2):
            chronic.append(x)
    opened_stall = (_open_once(
        conn,key=RESEARCH_STALL_KEY,kind='scheduler_prospect_research_stalled',
        title=f'P0 · 客户背调调度停滞（{len(stalled)} 条）',
        body=f'{len(stalled)} 条专用背调任务超过 24 小时未推进或运行超过 20 分钟。'
             '请检查 Worker 心跳、负责人队列及失败状态；不要盲目重复调用 AI。')
        if stalled else False)
    opened_zero = (_open_once(
        conn,key=RESEARCH_ZERO_KEY,kind='scheduler_prospect_research_zero_yield',
        title=f'P0 · AI 背调连续无效（{len(chronic)} 条）',
        body=f'{len(chronic)} 条专用背调任务连续两轮没有可核验证据并已隔离。'
             '请检查 Provider 调用、来源核验和研究预算，不要自动重试。')
        if len(chronic)>=3 else False)
    opened_ledger = (_open_once(
        conn,key=RESEARCH_LEDGER_KEY,
        kind='scheduler_prospect_research_ledger_gap',
        title=f'P0 · AI 背调证据未入台账（{len(ledger_gaps)} 条）',
        body=(f'{len(ledger_gaps)} 条任务已有独立核验的网页引文，'
              '但统一证据台账既未新增记录，也未判定为重复。'
              '请检查模型维度枚举、证据字段映射和受控恢复；'
              '不要为此直接重复付费搜索。'))
        if len(ledger_gaps)>=3 else False)
    resolved_stall = NS.resolve_notification(conn,RESEARCH_STALL_KEY) if (
        not stalled and _active_notice(conn,RESEARCH_STALL_KEY)) else False
    resolved_zero = NS.resolve_notification(conn,RESEARCH_ZERO_KEY) if (
        len(chronic)<3 and _active_notice(conn,RESEARCH_ZERO_KEY)) else False
    resolved_ledger = NS.resolve_notification(conn,RESEARCH_LEDGER_KEY) if (
        len(ledger_gaps)<3 and _active_notice(conn,RESEARCH_LEDGER_KEY)) else False
    return {'enabled':True,'stalled':len(stalled),'no_value':len(chronic),
            'ledger_gaps':len(ledger_gaps),'opened_ledger':opened_ledger,
            'resolved_ledger':resolved_ledger,
            'opened_stall':opened_stall,'opened_zero':opened_zero,
            'resolved_stall':resolved_stall,'resolved_zero':resolved_zero}


def _prospect_research_dispatch_gap(conn, now: dt.datetime) -> dict:
    """Catch an enabled canary omitted from Orchestrator for two cycles.

    Inspect persisted step results, not the parent run's generic 'completed'
    status. Only due cohort tasks count; intentional OFF/empty queues do not
    page the owner. This detects an unreachable auth-mode branch quickly.
    """
    if not BUSINESS_RESEARCH._enabled():
        return {'enabled':False,'eligible':0,'opened':False}
    import email_ai_provider as AIP
    if AIP.quota_wait_state("research_prospect_business_v2"):
        return {"enabled":True,"opened":False,"reason":"provider_quota_wait"}
    eligible=BUSINESS_RESEARCH.preview(conn,limit=1)['eligible']
    if not eligible:
        return {'enabled':True,'eligible':0,'opened':False,
                'resolved':NS.resolve_notification(conn,RESEARCH_DISPATCH_KEY)}
    cutoff=_fmt(now-dt.timedelta(minutes=RESEARCH_DISPATCH_WINDOW_MINUTES))
    steps=conn.execute(
        """SELECT s.result_json FROM worker_orchestrator_steps s
           JOIN worker_orchestrator_runs r ON r.id=s.run_id
           WHERE s.step_name='general_task_worker' AND s.status='completed'
             AND r.requested_by='orchestrator_background'
             AND s.finished_at>=?
           ORDER BY s.finished_at DESC LIMIT 2""", (cutoff,),
    ).fetchall()
    if not steps:
        return {'enabled':True,'eligible':eligible,'cycles_observed':0,
                'opened':False,'reason':'no_completed_general_step_yet'}
    reached=[]
    for step in steps:
        try: result=json.loads(step['result_json'] or '{}')
        except (ValueError,TypeError): result={}
        lane=result.get('owner_scoped_prospect_research_v2') or {}
        contact=result.get('owner_scoped_prospect_contact_v2') or {}
        reached.append(bool(lane.get('enabled') and
                            (int(lane.get('owner_lanes') or 0)>0
                             or int(lane.get('processed') or 0)>0
                             or int(contact.get('owner_lanes') or 0)>0)))
    if reached[0]:
        return {'enabled':True,'eligible':eligible,'cycles_observed':len(steps),
                'opened':False,
                'resolved':NS.resolve_notification(conn,RESEARCH_DISPATCH_KEY)}
    if len(steps)<2:
        return {'enabled':True,'eligible':eligible,'cycles_observed':len(steps),
                'opened':False,'reason':'await_second_cycle'}
    opened=_open_once(
        conn,key=RESEARCH_DISPATCH_KEY,
        kind='scheduler_prospect_research_dispatch_gap',
        title='P0 · AI 背调已开启但后台未领取任务',
        body=('灰度开关已开启且存在到期任务，但连续两次完成的后台通用'
              '调度步骤都没有进入负责人隔离的 V2 研究通道。'
              '请核对生产运行分支、Worker 接线和灰度名单；'
              '系统不会因此手工重试或对客户发信。'),
    )
    return {'enabled':True,'eligible':eligible,'cycles_observed':len(steps),
            'opened':opened,'resolved':False}


def _quota_notice(conn):
    import email_ai_provider as AIP
    if AIP.MODE!="codex":return {"active":False,"applicable":False}
    state=EFFICIENCY.circuit_state(AIP.RUNTIME_SETTINGS_PATH)
    key="scheduler-incident:codex-quota-wait"
    phase=state.get("phase")
    if phase=="available":
        active=_active_notice(conn,key)
        # A deleted or missing quota file alone cannot prove actual recovery.
        recovered=bool(state.get("recovered_at"))
        if active and not recovered:
            notice=conn.execute("SELECT last_occurred_at FROM crm_notifications WHERE dedupe_key=?",(key,)).fetchone()
            recovered=any(r["status"]=="completed" and r["receipt_source"] in ("new_codex_execution","cli_output_recovered") and r["started_at"]>notice["last_occurred_at"] for r in EFFICIENCY.audit_rows(conn,since=notice["last_occurred_at"]))
        return {"active":bool(active and not recovered),"resolved":NS.resolve_notification(conn,key) if active and recovered else False}
    opened=False
    if not _active_notice(conn,key):
        NS.upsert_notification(conn,dedupe_key=key,kind="scheduler_codex_quota_wait",severity="warning",
            title="Codex 额度暂停 / 等待恢复",
            body="状态："+str(phase)+"；下次允许探测："+str(state.get("probe_after") or "待核实")+"。自动调用等待额度；不得通过告警触发发送。")
        opened=True
    return {"active":True,"opened":opened,"phase":phase,"probe_after":state.get("probe_after")}


def reconcile(conn, *, now: dt.datetime | None = None) -> dict:
    current = now or dt.datetime.now()
    return {"ok": True, "version": VERSION,
            "followup": _followup_stuck(conn,current),
            "provider": _provider_failure_burst(conn,current),
            "quota": _quota_notice(conn),
            "zero_yield": _ai_zero_yield(conn,current),
            "prospect_research": _prospect_research_health(conn,current),
            "prospect_research_dispatch": _prospect_research_dispatch_gap(conn,current),
            "approved": False, "scheduled": False, "sent": False}
