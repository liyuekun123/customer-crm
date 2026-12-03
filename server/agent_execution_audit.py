"""Read-only company-wide Agent ledger for the authenticated administrator.

Workers already persist runs, steps, discovery batches and change logs.
This view never invokes a worker or treats a successful check as sales yield.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import json
import orchestrator_log_codec as LOG_CODEC
import re
import os
from pathlib import Path

SOURCES = {"all", "orchestrator", "discovery", "research", "change",
           "provider", "intake", "source_research", "held_research",
           "category_research", "first_touch", "acquisition", "agent_runtime"}
STEP_LABELS = {
    "inbound_sync": "客户来信和发送结果同步",
    "bounce_sync": "退信同步",
    "whatsapp_inbound_sync": "WhatsApp 收件核对",
    "commercial_progress_projector": "报价、样品及商机状态核对",
    "resolve_stale_drafts": "过期草稿和跟进任务检查",
    "intake_research": "入库客户和采购联系人研究",
    "general_task_worker": "CRM 待办处理与邮件草稿",
    "prospect_worker": "潜客队列分流",
    "gate_recovery": "受阻任务恢复检查",
    "daily_acquisition": "潜客发现、研究与入库",
    "notification_cleanup": "通知整理",
    "recalculate_today": "今日待办和成果重算",
}
_SENSITIVE = re.compile(
    r"(?:password|secret|token|api.key|authorization|cookie|credential|"
    r"private.key|body.text|body.html|html.body|prompt|email.address|"
    r"recipient|to.addr|cc.addr|bcc.addr|phone|whatsapp|signature|"
    r"attachment|smtp.auth|message.body)", re.I)
_MAILBOX = re.compile(r"[\w.+%-]+@[\w.-]+\.[a-zA-Z]{2,}")
VISIBLE_DAYS = 7
_ENTRY_TIMES = {
    "orchestrator": "started_at", "discovery": "started_at",
    "research": "started_at", "change": "changed_at",
    "provider": "started_at", "intake": "updated_at",
    "source_research": "created_at", "held_research": "created_at",
    "category_research": "created_at", "first_touch": "attempted_at",
    "acquisition": "updated_at",
}


def _today_beijing():
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def _visible_dates():
    today = _today_beijing()
    return today - timedelta(days=VISIBLE_DAYS-1), today


def _retention_meta():
    start, end = _visible_dates()
    return {"retention_days": VISIBLE_DAYS, "available_from": start.isoformat(),
            "available_to": end.isoformat()}


def _runtime_now():
    # Same Beijing calendar window as the original admin ledger.
    return datetime.combine(_today_beijing(),datetime.min.time(),tzinfo=ZoneInfo("Asia/Shanghai"))


def _runtime_store():
    # Not a user-controlled path and never enabled in production by this stage.
    root=os.environ.get("CRM_ISOLATED_AGENT_AUDIT_ROOT")
    if os.environ.get("CRM_TEST_MODE")!="1" or not root:return None
    from agent_runtime_audit import AuditStore
    return AuditStore(Path(root))


def _runtime_list(uid,day,limit,offset):
    store=_runtime_store()
    records,total,partial=store.list_day(uid,day,admin=True,now=_runtime_now(),limit=limit,offset=offset) if store else ([],0,False)
    items=[]
    for r in records:
        summary=r["summary"]
        items.append({"source":"agent_runtime","source_label":"新版 Agent（隔离）",
            "id":r["id"],"at":r["started_at"],"status":r["status"],
            "status_label":r["status"],"subject":r["task"],"origin":r["model"],
            "action":r["task"]+" / "+r["model"]+" / "+r["route_mode"],
            "result":f"模拟模型轮次 {summary['model_rounds']}；工具完成 {summary['tool_completed_unique']}；原文 {summary['opened_originals']}",
            "reason":r["terminal_reason"] or "", "outcome":"隔离验证，不计业务成果或真实付费"})
    return {"date":day,"source":"agent_runtime","offset":offset,"limit":limit,
            "total":total,"total_pages":max(1,(total+limit-1)//limit),
            "page":offset//limit+1,"has_more":offset+len(items)<total,
            "items":items,"read_only":True,"scope":"all_company_agent_runs_admin_only",
            "partial":partial,"isolated_only":True,"enabled":store is not None,**_retention_meta()}


def _ensure_visible_day(value):
    earliest, latest = _visible_dates()
    if not earliest <= date.fromisoformat(value) <= latest:
        raise ValueError(f"Agent 运行日志仅支持最近 {VISIBLE_DAYS} 天查询")


def _ensure_visible_entry(conn, source, entry_id):
    """The detail endpoint follows the same bounded window as the list."""
    column = _ENTRY_TIMES[source]
    table = _TABLES[source]
    key = "candidate_id" if source == "first_touch" else "id"
    row = conn.execute(
        f"SELECT {column} FROM {table} WHERE {key}=? LIMIT 1",
        (entry_id,)).fetchone()
    if not row or not row[0]:
        raise LookupError("日志记录不存在")
    try:
        _ensure_visible_day(str(row[0])[:10])
    except ValueError as exc:
        raise LookupError("该记录已超出最近 7 天可查窗口") from exc


def _admin(uid):
    if uid != "usr_alex":
        raise PermissionError("仅管理员可以查看全公司 Agent 任务日志")


def _date(value):
    value = value or _today_beijing().isoformat()
    try:
        if len(value) != 10 or date.fromisoformat(value).isoformat() != value:
            raise ValueError()
    except (TypeError, ValueError) as exc:
        raise ValueError("日期必须为 YYYY-MM-DD") from exc
    return value


def _parse(value):
    try:
        return json.loads(value or "{}")
    except (TypeError, ValueError):
        return {"error": "历史结果格式异常，无法解析为 JSON"}


def _safe(value, depth=0):
    """Bounded diagnostics; never expose credentials or raw email bodies."""
    if depth > 5:
        return "[深层明细已折叠]"
    if isinstance(value, dict):
        return {str(k): _safe(v, depth+1) for k, v in list(value.items())[:65]
                if not _SENSITIVE.search(str(k))}
    if isinstance(value, list):
        result = [_safe(v, depth+1) for v in value[:24]]
        if len(value) > 24:
            result.append(f"另有 {len(value)-24} 项")
        return result
    if isinstance(value, str):
        return _MAILBOX.sub("[邮箱隐藏]", value[:500])
    return value if value is None or isinstance(value, (int, float, bool)) else str(value)[:200]


def _nested(data, *keys):
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _num(data, *keys):
    value = _nested(data, *keys)
    try:
        return int(value or 0)
    except (ValueError, TypeError):
        return 0


def _summary(name, data, status, error):
    if status == "running":
        return "正在执行，尚无最终结论"
    if status == "failed":
        return "执行失败：" + str(_safe(error or _nested(data, "error") or "原因待核查"))[:160]
    skip = _nested(data, "skipped") or _nested(data, "inbound", "skipped")
    if skip:
        return f"本步骤已委托其他服务：{str(skip)[:100]}；本轮未产生业务变更"
    if name == "daily_acquisition":
        action = str(_nested(data, "action") or "")
        p3 = _nested(data, "p3_budget") or {}
        executed = len(p3.get("executed") or [])
        deferred = len(p3.get("deferred") or [])
        work = (
            f"低优先级补充任务本轮执行 {executed} 项、延期 {deferred} 项。"
            if p3.get("enabled") else ""
        )
        if action in {"discovery_cooldown", "discovery_scope_cooldown"}:
            cooldown = _nested(data, "cooldown") or {}
            until = str(cooldown.get("next_discovery_after") or "下一轮检查")
            return (
                f"新潜客搜索因连续无新增或近期相同范围无成果而冷却；"
                f"本轮没有发起新搜索，预计 {until} 后重新评估。"
                + work
            )
        return (("今日累计：潜客发现 %d，研究 %d，合格 %d，CRM 入库 %d，待审草稿 %d。"
                "本轮搜索结果见独立搜索记录。") % tuple(
                    _num(data, "daily_run", k) for k in (
                        "actual_discovered", "actual_researched", "actual_qualified",
                        "actual_promoted", "actual_first_touch_drafts"))) + work
    if name == "general_task_worker":
        return "待办盘点：受阻 %d，候选 %d，未到期 %d，需人工 %d；完成检查不等于写出邮件" % tuple(
            _num(data, "counts", k) for k in ("blocked", "candidate", "future", "needs_human"))
    if name == "intake_research":
        return "采购联系人研究 %d 家；具体对象和顺延原因见下方明细" % _num(
            data, "procurement_contact_research", "researched")
    if name == "commercial_progress_projector":
        return "核对客户 %d、事件 %d；新增报价 %d、新增商机 %d" % tuple(
            _num(data, k) for k in ("customers_checked", "events_checked",
                                      "quote_rows_created", "status_opportunities_created"))
    if name == "notification_cleanup":
        return "检查通知 %d 条，实际清理 %d 条" % (
            _num(data, "checked"), _num(data, "resolved_count"))
    if name == "prospect_worker":
        return "选中 %d 条；%s" % (_num(data, "selected"), str(
            _nested(data, "action") or "已核对")[:100])
    if name == "gate_recovery":
        return "检查恢复 %d 项，实际恢复 %d 项" % (
            _num(data, "recovery", "selected"), _num(data, "recovery", "summary", "recovered"))
    if name == "whatsapp_inbound_sync":
        return "检查 WhatsApp %d 项，新增导入 %d 项" % (
            _num(data, "inbound", "checked"), _num(data, "inbound", "imported"))
    if name == "recalculate_today":
        return "只重算当前状态及业务漏斗，本身不创建客户或邮件"
    return "执行检查已结束；详细执行结果和跳过原因见技术明细"


_QUERIES = {
    "orchestrator": """SELECT 'orchestrator' source,id,started_at at,status,
            requested_by origin,completed_steps metric,'后台调度周期' subject,
            COALESCE(stopped_after,'') note
        FROM worker_orchestrator_runs WHERE started_at>=? AND started_at<?""",
    "discovery": """SELECT 'discovery' source,id,started_at at,status,
            created_by origin,new_candidates metric,'潜客搜索批次' subject,
            '检索命中 '||COALESCE(found_companies,0)||
             ' / 新潜客 '||COALESCE(new_candidates,0)||
             ' / 合格 '||COALESCE(qualified_candidates,0) note
        FROM discovery_runs WHERE started_at>=? AND started_at<?""",
    "research": """SELECT 'research' source,id,started_at at,status,
            actor origin,requested_limit metric,'Agent 研究批次' subject,
            COALESCE(acquisition_run_id,'') note
        FROM agent_work_runs WHERE started_at>=? AND started_at<?""",
    "change": """SELECT 'change' source,CAST(MIN(id) AS TEXT) id,
            MAX(changed_at) at,'recorded' status,actor origin,COUNT(*) metric,
            entity||' / '||entity_id subject,
            substr(COALESCE(reason,''),1,180) note
        FROM change_log WHERE changed_at>=? AND changed_at<?
            AND trim(COALESCE(worker_run_id,''))<>''
        GROUP BY worker_run_id,entity,entity_id,actor,reason""",
    "provider": """SELECT 'provider' source,id,started_at at,status,
            COALESCE(receipt_source,provider_mode,'unknown') origin,
            NULL metric,COALESCE(task_name,'AI Provider 请求') subject,
            COALESCE(model,'')||CASE WHEN COALESCE(error,'')<>'' THEN ' / 调用异常，原始诊断受限' ELSE '' END note
        FROM provider_call_audit WHERE started_at>=? AND started_at<?""",
    "intake": """SELECT 'intake' source,id,updated_at at,status,
            'crm_intake_research' origin,attempts metric,
            '客户背景研究 / '||customer_id subject,
            COALESCE(last_error,'') note
        FROM crm_intake_research_jobs WHERE updated_at>=? AND updated_at<?""",
    "source_research": """SELECT 'source_research' source,id,created_at at,status,
            'independent_source_research' origin,new_lead_count metric,
            '外部独立来源研究 / '||candidate_id subject,
            '检索 '||COALESCE(query_count,0)||' / 新线索 '||
             COALESCE(new_lead_count,0)||' / '||COALESCE(error,'') note
        FROM qg09_external_research_runs WHERE created_at>=? AND created_at<?""",
    "held_research": """SELECT 'held_research' source,id,created_at at,status,
            'held_prospect_research' origin,new_hints metric,
            '暂挂潜客证据复核 / '||candidate_id subject,
            COALESCE(gap_type,'')||' / '||COALESCE(error,'') note
        FROM qg13_held_research_runs WHERE created_at>=? AND created_at<?""",
    "category_research": """SELECT 'category_research' source,id,created_at at,status,
            'official_category_research' origin,official_new_pages metric,
            '官网产品类别复核 / '||candidate_id subject,
            COALESCE(error,'') note
        FROM prospect_category_enrichment_runs WHERE created_at>=? AND created_at<?""",
    "first_touch": """SELECT 'first_touch' source,candidate_id id,attempted_at at,
            'checked' status,'first_touch_readiness' origin,NULL metric,
            '潜客首封准备 / '||candidate_id subject,
            COALESCE(last_block,'')||' / 下次 '||COALESCE(retry_after,'') note
        FROM category_first_touch_attempts WHERE attempted_at>=? AND attempted_at<?""",
    "acquisition": """SELECT 'acquisition' source,id,updated_at at,status,
            'daily_acquisition' origin,actual_promoted metric,
            '当日获客漏斗 / '||business_date subject,
            '发现 '||COALESCE(actual_discovered,0)||
             ' / 研究 '||COALESCE(actual_researched,0)||
             ' / 合格 '||COALESCE(actual_qualified,0)||
             ' / 入库 '||COALESCE(actual_promoted,0)||
             ' / 草稿 '||COALESCE(actual_first_touch_drafts,0) note
        FROM acquisition_daily_runs WHERE updated_at>=? AND updated_at<?""",
}
_TABLES = {
    "orchestrator": "worker_orchestrator_runs",
    "discovery": "discovery_runs",
    "research": "agent_work_runs",
    "change": "change_log",
    "provider": "provider_call_audit",
    "intake": "crm_intake_research_jobs",
    "source_research": "qg09_external_research_runs",
    "held_research": "qg13_held_research_runs",
    "category_research": "prospect_category_enrichment_runs",
    "first_touch": "category_first_touch_attempts",
    "acquisition": "acquisition_daily_runs",
}


def list_entries(conn, uid, *, day=None, source="all", limit=25, offset=0):
    _admin(uid)
    day = _date(day)
    _ensure_visible_day(day)
    if source not in SOURCES:
        raise ValueError("未知日志来源")
    limit = max(1, min(int(limit), 50))
    offset = int(offset)
    if offset < 0 or offset > 1000000:
        raise ValueError("日志页码超出可查询范围")
    if source=="agent_runtime":
        return _runtime_list(uid,day,limit,offset)
    kinds = (list(_QUERIES) if source == "all" else
             ["research", "source_research", "held_research", "category_research",
              "intake"] if source == "research" else [source])
    import database_access as DB_ACCESS
    if DB_ACCESS.db_dialect(conn) == "postgresql":
        existing = {r[0] for r in conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = ANY(current_schemas(false))"
        )}
    else:
        existing = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    kinds = [kind for kind in kinds if _TABLES[kind] in existing]
    # Older employee fixtures and pre-migration deployments may have a table
    # without the newest optional audit columns; omit that source safely.
    required = {
        "provider": {"receipt_source", "provider_mode", "model", "task_name"},
        "intake": {"attempts", "last_error"},
        "category_research": {"official_new_pages"},
        "first_touch": {"last_block", "retry_after"},
    }
    kinds = [kind for kind in kinds if not required.get(kind) or
             required[kind].issubset(DB_ACCESS.table_columns(conn, _TABLES[kind]))]
    if not kinds:
        return {"date": day, "source": source, "offset": offset, "limit": limit,
                "total": 0, "total_pages": 1, "page": 1,
                "has_more": False, "items": [], "read_only": True,
                "scope": "all_company_agent_runs_admin_only", **_retention_meta()}
    sql = " UNION ALL ".join(_QUERIES[k] for k in kinds)
    query_args = [v for kind in kinds for v in (
        day, (date.fromisoformat(day)+timedelta(days=1)).isoformat())]
    total = int(conn.execute(
        "SELECT COUNT(*) FROM (" + sql + ")", query_args).fetchone()[0])
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM (" + sql + ") ORDER BY at DESC,source,id DESC LIMIT ? OFFSET ?",
        query_args + [limit, offset])]
    more = offset + len(rows) < total
    labels = {"orchestrator": "后台调度", "discovery": "潜客搜索",
              "research": "Agent 研究", "change": "客户／任务字段变更",
              "provider": "AI Provider 调用", "intake": "CRM 入库研究",
              "source_research": "独立来源调查", "held_research": "暂挂证据复核",
              "category_research": "官网类别复核", "first_touch": "首封准备检查",
              "acquisition": "获客漏斗快照"}
    # A completed periodic inspection is not itself evidence of customer work.
    # Only explicitly linked change_log rows count as recorded business changes.
    run_ids = [r["id"] for r in rows if r["source"] == "orchestrator"]
    changes_by_run = {}
    if run_ids and "change_log" in existing:
        marks = ",".join("?" for _ in run_ids)
        changes_by_run = {r[0]: r[1] for r in conn.execute(
            "SELECT worker_run_id,COUNT(*) FROM change_log "
            "WHERE worker_run_id IN (" + marks + ") GROUP BY worker_run_id",
            run_ids)}
    status_labels = {
        "completed": "已完成", "success": "已完成", "succeeded": "已完成",
        "failed": "失败", "error": "失败", "running": "执行中",
        "recorded": "有变更", "checked": "已检查", "blocked": "受阻",
        "skipped": "已跳过", "pending": "等待中", "paused": "已暂停",
    }
    actions = {
        "orchestrator": "按计划检查来信、跟进待办、潜客处理等自动任务",
        "discovery": "搜索新的潜在客户并核对是否值得保留",
        "research": "研究待处理的潜客及其采购线索",
        "change": "由后台任务更新 CRM 客户或待办字段",
        "provider": "请求 AI 服务处理写信或研究任务",
        "intake": "研究准备进入 CRM 的客户资料",
        "source_research": "从独立来源补充潜客证据",
        "held_research": "重新核对暂时搁置的潜客",
        "category_research": "核对潜客官网产品及适用类别",
        "first_touch": "判断潜客是否具备首封开发信条件",
        "acquisition": "记录今天获客各阶段的累计进度",
    }
    for item in rows:
        kind = item["source"]
        item["source_label"] = labels[kind]
        item["status_label"] = status_labels.get(
            str(item["status"] or "").lower(), "已记录")
        item["action"] = actions[kind]
        item["reason"] = ""
        metric = int(item["metric"] or 0)
        if kind == "orchestrator":
            changed = changes_by_run.get(item["id"], 0)
            item["business_changes"] = changed
            item["result"] = f"核对了 {metric} 个步骤；关联的实际字段变更 {changed} 条"
            if changed == 0 and item["status"] == "completed":
                item["reason"] = "本轮主要是例行检查，未记录到新业务字段变更。"
        elif kind == "discovery":
            item["result"] = f"新发现候选 {metric} 家（不等于已合格或已入 CRM）"
            if metric == 0:
                item["reason"] = "本批次没有新增候选；搜索命中不代表新增客户。"
        elif kind == "change":
            item["result"] = f"已记录 {metric} 项字段修改，展开查看原值和新值"
        elif kind == "acquisition":
            item["result"] = ("今日累计：" + str(item["note"] or "").replace(" / ", "，") +
                              "；这是累计快照，不是本轮新增")
        elif kind == "provider":
            item["result"] = "AI 请求状态：" + item["status_label"]
        elif kind == "first_touch":
            item["result"] = "已核对首封开发信准备条件，不代表已创建或发送邮件"
            item["reason"] = str(item["note"] or "").split(" / 下次 ")[0][:180]
        elif kind == "research":
            item["result"] = ("研究批次：" + item["status_label"] +
                              "；计划处理数 " + str(metric) +
                              "（不是实际成功数），展开查看结果")
        elif kind == "source_research":
            item["result"] = f"独立来源补充了 {metric} 条新线索；尚需核实可信度"
        elif kind == "held_research":
            item["result"] = f"发现 {metric} 条新证据提示；不等于采购资格已获确认"
        elif kind == "category_research":
            item["result"] = f"新增 {metric} 条官网产品类别证据；不等于确认采购"
        elif kind == "intake":
            item["result"] = f"背景研究尝试 {metric} 次，当前状态：" + item["status_label"]
        else:
            item["result"] = ("执行状态：" + item["status_label"] +
                              "；实际研究结果及阻断原因见明细")
        if str(item["status"] or "").lower() in ("failed", "error", "blocked"):
            item["reason"] = str(item["note"] or "执行受阻，请查看明细")[:180]
        item["outcome"] = (
            "已记录真实字段变更" if kind == "change"
            else "新增 %s 条候选（不等于合格客户）" % (item["metric"] or 0)
            if kind == "discovery"
            else "只读记录，具体判断见详情" if kind in (
                "provider","intake","source_research","held_research",
                "category_research","first_touch","acquisition")
            else "执行完成，展开查看各步实际结果"
            if item["status"] == "completed" else "进行中／异常，查看详情")
    return {"date": day, "source": source, "offset": offset, "limit": limit,
            "page": offset // limit + 1, "total": total,
            "total_pages": max(1, (total + limit - 1) // limit),
            "has_more": more, "items": rows, "read_only": True,
            "scope": "all_company_agent_runs_admin_only", **_retention_meta()}


def entry_detail(conn, uid, source, entry_id):
    _admin(uid)
    if source not in SOURCES - {"all"} or not re.fullmatch(r"[\w-]{1,80}", entry_id):
        raise ValueError("未知日志记录")
    if source=="agent_runtime":
        store=_runtime_store()
        if not store:raise LookupError("新版 Agent 隔离日志尚未启用")
        return {"source":source,"run":store.detail(uid,entry_id,admin=True,
            now=_runtime_now()),"read_only":True}
    _ensure_visible_entry(conn, source, entry_id)
    if source == "orchestrator":
        r = conn.execute("""SELECT id,status,requested_by,started_at,finished_at,
                   completed_steps,stopped_after,error FROM worker_orchestrator_runs
                   WHERE id=?""", (entry_id,)).fetchone()
        if not r:
            raise LookupError("调度周期不存在")
        steps = []
        for step in conn.execute("""SELECT step_index,step_name,status,started_at,
                     finished_at,duration_ms,result_json,error
                     FROM worker_orchestrator_steps WHERE run_id=?
                     ORDER BY step_index,id""", (entry_id,)):
            item = dict(step)
            data = _parse(LOG_CODEC.decode_step(item["step_name"], item.pop("result_json"), conn=conn))
            item["label"] = STEP_LABELS.get(item["step_name"], item["step_name"])
            item["summary"] = _summary(item["step_name"], data, item["status"], item.get("error"))
            item["details"] = _safe(data)
            item["error"] = _safe(item["error"] or "")
            steps.append(item)
        changes = [dict(c) for c in conn.execute("""SELECT entity,entity_id,field,
                  changed_at,actor,substr(reason,1,220) reason
                  FROM change_log WHERE worker_run_id=?
                  ORDER BY changed_at,id LIMIT 101""", (entry_id,))]
        return {"source": source, "run": dict(r), "steps": steps,
                "changes": changes[:100], "changes_truncated": len(changes)>100,
                "read_only": True}
    if source == "discovery":
        r = conn.execute("""SELECT id,status,created_by,started_at,completed_at,
             found_companies,new_candidates,qualified_candidates,error,
             progress_json,funnel_stats_json FROM discovery_runs WHERE id=?""",
             (entry_id,)).fetchone()
        if not r:
            raise LookupError("搜索批次不存在")
        data = dict(r)
        data["progress"] = _safe(_parse(data.pop("progress_json")))
        data["funnel"] = _safe(_parse(data.pop("funnel_stats_json")))
        data["error"] = _safe(data.get("error") or "")
        return {"source": source, "run": data, "read_only": True}
    if source == "research":
        r = conn.execute("""SELECT id,status,actor,acquisition_run_id,
             started_at,finished_at,requested_limit,result_json
             FROM agent_work_runs WHERE id=?""", (entry_id,)).fetchone()
        if not r:
            raise LookupError("Agent 研究批次不存在")
        data = dict(r)
        data["result"] = _safe(_parse(data.pop("result_json")))
        return {"source": source, "run": data, "read_only": True}
    extra_sql = {
        "provider": """SELECT id,task_name,prompt_version,provider_mode,model,
            status,customer_id,crm_task_id,prospect_candidate_id,receipt_source,
            receipt_id,error,started_at,finished_at FROM provider_call_audit WHERE id=?""",
        "intake": """SELECT id,customer_id,status,attempts,due_at,last_error,
            result_json,created_at,updated_at FROM crm_intake_research_jobs WHERE id=?""",
        "source_research": """SELECT id,candidate_id,status,query_count,lead_count,
            new_lead_count,error,created_at,finished_at
            FROM qg09_external_research_runs WHERE id=?""",
        "held_research": """SELECT id,candidate_id,gap_type,status,query_count,
            result_count,new_hints,error,created_at,finished_at
            FROM qg13_held_research_runs WHERE id=?""",
        "category_research": """SELECT id,candidate_id,domain,status,
            inspected_urls,official_new_pages,resulting_categories,error,
            created_at,finished_at FROM prospect_category_enrichment_runs WHERE id=?""",
        "first_touch": """SELECT candidate_id,last_block,attempted_at,retry_after
            FROM category_first_touch_attempts WHERE candidate_id=?""",
        "acquisition": """SELECT id,business_date,status,actual_discovered,
            actual_researched,actual_qualified,actual_promoted,
            actual_first_touch_drafts,stop_reason,last_action,last_error,
            started_at,updated_at,completed_at
            FROM acquisition_daily_runs WHERE id=?""",
    }
    if source in extra_sql:
        row = conn.execute(extra_sql[source], (entry_id,)).fetchone()
        if not row:
            raise LookupError("执行明细不存在")
        data = dict(row)
        if "result_json" in data:
            data["result"] = _safe(_parse(data.pop("result_json")))
        if source=="provider":
            # Optional existing JSON column, no schema migration on read.
            import database_access as DB_ACCESS
            columns=DB_ACCESS.table_columns(conn, "provider_call_audit")
            routing={}
            if "skill_routing_json" in columns:
                raw=conn.execute("SELECT skill_routing_json FROM provider_call_audit WHERE id=?",(entry_id,)).fetchone()
                routing=_parse(raw[0]) if raw else {}
            from agent_runtime_audit import legacy_activity
            data["observed_research"]=legacy_activity(routing,data.get("provider_mode"))
            # Raw provider error text may contain private request data.
            data["error"]="调用异常，原始诊断受限" if data.get("error") else None
        return {"source": source, "run": _safe(data), "read_only": True}
    r = conn.execute("""SELECT * FROM change_log WHERE id=?
            AND trim(COALESCE(worker_run_id,''))<>''""", (entry_id,)).fetchone()
    if not r:
        raise LookupError("字段变更记录不存在")
    key = dict(r)
    changes = [dict(x) for x in conn.execute("""SELECT id,entity,entity_id,field,
              old_value,new_value,actor,reason,worker_run_id,changed_at
              FROM change_log WHERE worker_run_id=? AND entity=? AND entity_id=?
                 AND actor=? AND reason=? ORDER BY id DESC LIMIT 80""",
              (key["worker_run_id"],key["entity"],key["entity_id"],
               key["actor"],key["reason"]))]
    for item in changes:
        item["old_value"] = _safe(item.get("old_value"))
        item["new_value"] = _safe(item.get("new_value"))
    return {"source": source, "run": {
                "id": entry_id, "worker_run_id": key["worker_run_id"],
                "entity": key["entity"], "entity_id": key["entity_id"],
                "actor": key["actor"], "reason": key["reason"]},
            "changes": changes, "read_only": True}
