"""读模型：把库里的行组装成前端直接可用的结构。

放这里而不是 app.py，是因为「客户卡」的富化逻辑（节奏、发送时间、主备收件人）
被看板 / 工作台 / 客户详情多处复用。
"""
import datetime
import json
import os
import re
from typing import Dict, List, Optional

import opportunity_service as OPS
import prospect_discovery_service as PDS
import scheduled_overdue_watchdog as SCHEDULED_OVERDUE
import lanjing_retained_task_scheduler as RETAINED_SCHEDULER
from services import (cadence, send_plan, CADENCE_STATUSES,
                      local_state, local_of_bj, tz_for, bj_now_str,
                      WA_LOCAL_HHMM, WORK_WINDOW_HHMM)
from taxonomy import STAGE_OF, STATUSES, ACTIVE_STATUSES


def _d(s: Optional[str]):
    if not s:
        return None
    try:
        return datetime.datetime.fromisoformat(str(s)[:19])
    except ValueError:
        return None


def days_since(s: Optional[str], ref: Optional[datetime.date] = None):
    dt = _d(s)
    if not dt:
        return None
    ref = ref or datetime.date.today()
    return (ref - dt.date()).days


# ---------------------------------------------------------------- 联系人主备
PRIMARY_SQL = """
  (SELECT k.name FROM contacts k WHERE k.customer_id=c.id AND k.is_primary=1
     ORDER BY k.id LIMIT 1) primary_name,
  (SELECT k.email FROM contacts k WHERE k.customer_id=c.id AND k.is_primary=1
     ORDER BY k.id LIMIT 1) primary_email,
  (SELECT k.name FROM contacts k WHERE k.customer_id=c.id AND k.is_fallback=1
     ORDER BY k.id LIMIT 1) fallback_name,
  (SELECT k.email FROM contacts k WHERE k.customer_id=c.id AND k.is_fallback=1
     ORDER BY k.id LIMIT 1) fallback_email
"""

COUNT_SQL = """
  (SELECT COUNT(*) FROM events e WHERE e.customer_id=c.id) n_events,
  (SELECT COUNT(*) FROM events e WHERE e.customer_id=c.id AND e.direction='in') n_inbound,
  (SELECT COUNT(*) FROM events e WHERE e.customer_id=c.id AND e.direction='in'
     AND COALESCE(e.intent,'') NOT IN ('自动回复','休假中','无关推销')) n_inbound_real,
  (SELECT COUNT(*) FROM contacts k WHERE k.customer_id=c.id) n_contacts,
  (SELECT COUNT(*) FROM contacts k WHERE k.customer_id=c.id AND COALESCE(k.email,'')<>''
     AND k.is_do_not_send=0) n_sendable,
  (SELECT MAX(e.occurred_at_bj) FROM events e WHERE e.customer_id=c.id) last_event_at,
  (SELECT t.due_date FROM tasks t WHERE t.customer_id=c.id AND t.status='open'
     AND t.kind='action' ORDER BY t.due_date LIMIT 1) next_due,
  (SELECT t.action FROM tasks t WHERE t.customer_id=c.id AND t.status='open'
     AND t.kind='action' ORDER BY t.due_date LIMIT 1) next_action,
  (SELECT COUNT(*) FROM tasks t WHERE t.customer_id=c.id AND t.status='open'
     AND t.kind='action') n_tasks_open
"""


def enrich(c: dict, with_send: bool = False) -> dict:
    """给一行客户补上派生字段：阶段、节奏、待跟进天数。"""
    d = dict(c)
    d["stage"] = STAGE_OF.get(d.get("status") or "", "—")
    d["days_since_first"] = days_since(d.get("first_touch_at"))
    d["days_since_last"] = days_since(d.get("last_touch_at"))
    d["cadence"] = (cadence(d["days_since_first"], d["days_since_last"])
                    if (d.get("status") in CADENCE_STATUSES) else None)
    if with_send:
        d["send"] = send_plan(d.get("country"), d.get("tz"))
        d["send"]["local_time"] = d.get("send_local_time") or "09:00"
    # 「该跟进了」：到点且不是静默期
    d["need_followup"] = bool(d["cadence"] and d["cadence"]["due"])
    return d


def fetch_customers(conn, q: str = "", country: str = "", priority: str = "",
                    status: str = "", stage: str = "", excluded: str = "0",
                    need_followup: bool = False, limit: int = 500,
                    offset: int = 0, order: str = "priority") -> dict:
    where, args = [], []
    if excluded == "0":
        where.append("c.excluded=0")
    elif excluded == "1":
        where.append("c.excluded=1")
    where.append("COALESCE(c.merged_into,'')=''")      # 已合并的源客户不再单独出现
    if q:
        import database_access as DB_ACCESS
        op = DB_ACCESS.sql_for(conn, sqlite="LIKE", pg="ILIKE")
        where.append(f"(c.id {op} ? OR c.name {op} ? OR COALESCE(c.aliases,'') {op} ? "
                     f"OR COALESCE(c.norm_name,'') {op} ? OR COALESCE(c.domain,'') {op} ? "
                     f"OR COALESCE(c.country,'') {op} ?)")
        args += [f"%{q}%"] * 6
    if country:
        where.append("COALESCE(c.country,'未标注')=?")
        args.append(country)
    if priority:
        where.append("c.priority=?")
        args.append(priority)
    if status:
        where.append("c.status=?")
        args.append(status)
    if stage:
        want = [s for s in STATUSES if STAGE_OF.get(s) == stage]
        if want:
            where.append("c.status IN (%s)" % ",".join("?" * len(want)))
            args += want
    clause = ("WHERE " + " AND ".join(where)) if where else ""

    import database_access as DB_ACCESS
    name_ord = DB_ACCESS.sql_for(conn, sqlite="c.name", pg='c.name COLLATE "C" NULLS FIRST')
    order_sql = {
        "priority": f"ORDER BY (c.priority IS NULL), c.priority, (c.score IS NULL), c.score DESC, {name_ord}, c.id",
        "recent": f"ORDER BY last_event_at DESC NULLS LAST, {name_ord}, c.id",
        "name": f"ORDER BY {name_ord}, c.id",
        "country": f"ORDER BY COALESCE(c.country,'zz'), {name_ord}, c.id",
    }.get(order, f"ORDER BY (c.priority IS NULL), c.priority, {name_ord}, c.id")

    sql = f"SELECT c.*, {COUNT_SQL}, {PRIMARY_SQL} FROM customers c {clause} {order_sql} LIMIT ? OFFSET ?"
    rows = [enrich(dict(r)) for r in conn.execute(sql, args + [limit, offset])]
    if need_followup:
        rows = [r for r in rows if r["need_followup"]]
    total = conn.execute(f"SELECT COUNT(*) FROM customers c {clause}", args).fetchone()[0]
    return {"total": total, "items": rows}


def customer_card(conn, cid: str) -> Optional[dict]:
    row = conn.execute(
        f"SELECT c.*, {COUNT_SQL}, {PRIMARY_SQL} FROM customers c WHERE c.id=?", (cid,)
    ).fetchone()
    if not row:
        return None
    d = enrich(dict(row), with_send=True)
    contacts = [dict(r) for r in conn.execute(
        "SELECT * FROM contacts WHERE customer_id=? "
        "ORDER BY is_primary DESC, is_fallback DESC, (level IS NULL), level, id", (cid,))]
    import quickemailverification_service as QEV
    d["contacts"]=QEV.enrich_contact_verifications(conn, contacts)
    import lanjing_qev_contact_recovery as RECOVERY
    d["contact_recovery_jobs"]=RECOVERY.customer_snapshot(conn,cid)
    import lanjing_manual_buyer_research as BUYER_RESEARCH
    d["manual_buyer_research"]=BUYER_RESEARCH.snapshot(conn,cid)
    return d


# ---------------------------------------------------------------- 看板商业进展
_COMMERCIAL_STAGE_LABELS = {
    "engaged": "已互动",
    "qualified": "需求已确认",
    "quote_sample": "报价/样品",
    "trial": "测试中",
    "negotiating": "商务推进",
}
_POSITIVE_COMMERCIAL_STAGES = tuple(_COMMERCIAL_STAGE_LABELS)


def _product_codes(value) -> list[str]:
    if not value:
        return []
    try:
        data = json.loads(value) if isinstance(value, str) else value
    except Exception:
        data = []
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        code = str(item or "").strip()
        if code and code not in out:
            out.append(code)
    return out


def board_commercial_progress(conn, *, excluded: str = "0", limit: int = 120) -> dict:
    """Read-only customer-level commercial progress for the main board.

    `quoted` is evidence-based: at least one real row in quotes.
    `interested` is intentionally stricter than "replied": only active positive
    Opportunity stages count, so generic replies/autoreplies never inflate it.
    """
    customer_where = "c.excluded=0" if excluded == "0" else "1=1"
    customer_where += " AND COALESCE(c.merged_into,'')=''"
    limit = max(1, min(int(limit or 120), 300))

    quoted_total = conn.execute(
        f"""SELECT COUNT(DISTINCT c.id)
            FROM customers c JOIN quotes q ON q.customer_id=c.id
            WHERE {customer_where}"""
    ).fetchone()[0]
    import database_access as DB_ACCESS
    qp_expr = DB_ACCESS.sql_for(
        conn,
        sqlite="GROUP_CONCAT(DISTINCT COALESCE(NULLIF(q.product_code,''),NULLIF(q.product_name,'')))",
        pg="STRING_AGG(DISTINCT COALESCE(NULLIF(q.product_code,''),NULLIF(q.product_name,'')), ',')",
    )
    quoted_rows = [dict(r) for r in conn.execute(
        f"""SELECT c.id,c.name,c.country,c.priority,
                   COUNT(q.id) quote_count,
                   MAX(q.created_at) latest_quote_at,
                   {qp_expr} quoted_products,
                   (SELECT so.stage FROM sales_opportunities so
                    WHERE so.customer_id=c.id
                      AND so.stage IN ({','.join('?' for _ in _POSITIVE_COMMERCIAL_STAGES)})
                    ORDER BY COALESCE(so.updated_at,so.created_at) DESC,so.id DESC LIMIT 1) opportunity_stage
            FROM customers c JOIN quotes q ON q.customer_id=c.id
            WHERE {customer_where}
            GROUP BY c.id,c.name,c.country,c.priority
            ORDER BY MAX(q.created_at) DESC,c.name
            LIMIT ?""",
        (*_POSITIVE_COMMERCIAL_STAGES, limit),
    )]
    for row in quoted_rows:
        row["commercial_type"] = "quoted"
        row["quoted_products"] = [
            x.strip() for x in str(row.get("quoted_products") or "").split(",") if x.strip()
        ]
        stage = str(row.get("opportunity_stage") or "")
        row["stage_label"] = _COMMERCIAL_STAGE_LABELS.get(stage)

    placeholders = ",".join("?" for _ in _POSITIVE_COMMERCIAL_STAGES)
    opportunity_rows = [dict(r) for r in conn.execute(
        f"""SELECT c.id,c.name,c.country,c.priority,
                   so.id opportunity_id,so.title,so.stage,so.priority opportunity_priority,
                   so.product_codes_json,so.application,so.demand_summary,
                   COALESCE(so.updated_at,so.created_at) commercial_updated_at,
                   (SELECT COUNT(*) FROM quotes q WHERE q.customer_id=c.id) quote_count,
                   (SELECT MAX(q.created_at) FROM quotes q WHERE q.customer_id=c.id) latest_quote_at
            FROM customers c JOIN sales_opportunities so ON so.customer_id=c.id
            WHERE {customer_where}
              AND so.stage IN ({placeholders})
              AND so.id=(
                  SELECT so2.id FROM sales_opportunities so2
                  WHERE so2.customer_id=c.id AND so2.stage=so.stage
                  ORDER BY COALESCE(so2.updated_at,so2.created_at) DESC,so2.id DESC LIMIT 1
              )
            ORDER BY COALESCE(so.updated_at,so.created_at) DESC,c.name
            LIMIT ?""",
        (*_POSITIVE_COMMERCIAL_STAGES, limit),
    )]
    for row in opportunity_rows:
        row["commercial_type"] = "opportunity"
        row["product_codes"] = _product_codes(row.pop("product_codes_json", None))
        row["stage_label"] = _COMMERCIAL_STAGE_LABELS.get(str(row.get("stage") or ""), row.get("stage"))

    # Historical CRM rows can already carry the explicit customer status
    # “样品/报价中” even when the V3 Opportunity table was introduced later.
    # Use that status only as a fallback for interest/quote-sample visibility;
    # never use it to claim a real quote exists.
    positive_customer_ids = {str(x.get("id") or "") for x in opportunity_rows if x.get("id")}
    fallback_rows = [dict(r) for r in conn.execute(
        f"""SELECT c.id,c.name,c.country,c.priority,
                   'quote_sample' stage,
                   '客户状态：样品/报价中（历史结构化兜底）' title,
                   NULL opportunity_id,
                   NULL application,
                   NULL demand_summary,
                   c.updated_at commercial_updated_at,
                   (SELECT COUNT(*) FROM quotes q WHERE q.customer_id=c.id) quote_count,
                   (SELECT MAX(q.created_at) FROM quotes q WHERE q.customer_id=c.id) latest_quote_at
            FROM customers c
            WHERE {customer_where} AND c.status='样品/报价中'
            ORDER BY c.updated_at DESC,c.name"""
    ) if str(r["id"] or "") not in positive_customer_ids]
    for row in fallback_rows:
        row["commercial_type"] = "customer_status_fallback"
        row["product_codes"] = []
        row["stage_label"] = _COMMERCIAL_STAGE_LABELS["quote_sample"]

    # `opportunity_rows` is one latest Opportunity per customer+stage. Build a
    # customer-level "interested" view from Opportunities plus the legacy status
    # fallback so multiple product projects do not inflate the customer count.
    interested_rows = []
    seen_interested = set()
    for row in [*opportunity_rows, *fallback_rows]:
        cid = str(row.get("id") or "")
        if cid and cid not in seen_interested:
            seen_interested.add(cid)
            interested_rows.append(row)
    interested_total = len(interested_rows)

    # Stage drill-downs remain customer-level. Legacy fallback belongs only to
    # quote_sample, since that is exactly what the historical status means.
    stage_items: dict[str, list[dict]] = {}
    stage_counts = {stage: 0 for stage in _POSITIVE_COMMERCIAL_STAGES}
    for stage in _POSITIVE_COMMERCIAL_STAGES:
        items = [x for x in opportunity_rows if x.get("stage") == stage]
        if stage == "quote_sample":
            items += fallback_rows
        deduped = []
        seen = set()
        for row in items:
            cid = str(row.get("id") or "")
            if cid and cid not in seen:
                seen.add(cid)
                deduped.append(row)
        stage_items[stage] = deduped
        stage_counts[stage] = len(deduped)

    def category(key: str, label: str, items: list[dict], n: int) -> dict:
        return {"key": key, "label": label, "n": int(n or 0), "items": items}

    categories = [
        category("quoted", "已报价", quoted_rows, quoted_total),
        category("interested", "有兴趣", interested_rows, interested_total),
    ]
    for stage in ("qualified", "quote_sample", "trial", "negotiating"):
        categories.append(category(
            stage,
            _COMMERCIAL_STAGE_LABELS[stage],
            stage_items.get(stage, []),
            stage_counts.get(stage, 0),
        ))
    return {
        "categories": categories,
        "definitions": {
            "quoted": "存在真实报价台账记录",
            "interested": "存在已互动/需求确认/报价样品/测试/商务推进的活跃商机；历史客户状态‘样品/报价中’可作为可见性兜底；普通回复不计入",
        },
    }


# ---------------------------------------------------------------- 看板 (UP-02)
def board(conn, excluded: str = "0", limit_per_col: int = 60) -> dict:
    where = "c.excluded=0" if excluded == "0" else "1=1"
    base = f"FROM customers c WHERE {where} AND COALESCE(c.merged_into,'')=''"
    counts = {r["status"]: r["n"] for r in conn.execute(
        f"SELECT COALESCE(status,'') status, COUNT(*) n {base} GROUP BY status")}
    cols = []
    for st in STATUSES:
        rows = [enrich(dict(r)) for r in conn.execute(
            f"""SELECT c.id, c.name, c.country, c.priority, c.score, c.status_raw,
                       {COUNT_SQL} {base} AND c.status=? 
                ORDER BY (c.priority IS NULL), c.priority,
                         last_event_at DESC NULLS LAST, c.id LIMIT ?""", (st, limit_per_col))]
        cols.append({"status": st, "stage": STAGE_OF.get(st, "—"),
                     "n": counts.get(st, 0), "items": rows})
    return {
        "columns": cols,
        "total": sum(counts.values()),
        "commercial_progress": board_commercial_progress(
            conn, excluded=excluded, limit=max(limit_per_col, 80)
        ),
    }


# The dedicated autonomous retained-customer research lane is not an
# appointment with a human, and due_date is an eligibility timestamp, not a
# promise that a 2-item Worker batch can finish the entire queue at once.
RETAINED_RESEARCH_TYPES=(
    "lanjing_existing_contact_replacement",
    "lanjing_existing_product_application_research",
)
RETAINED_RESEARCH_ACTIVE=("research_due","research_retry")

# This legacy personal workbench is the signed Alex workspace, not the
# company-admin audit view. Native mode and any multi-user database fail
# closed on unassigned customers. Single-user pre-cutover databases retain
# their legacy unassigned rows only; display names never authorize a row.
def _alex_workbench_strict(conn):
    return os.environ.get("CRM_NATIVE_EMPLOYEE_ROUTING")=="1" or bool(conn.execute(
        "SELECT 1 FROM crm_users WHERE id<>'usr_alex' LIMIT 1").fetchone())

def _alex_customer_scope(conn,alias="c"):
    own=f"{alias}.owner_user_id='usr_alex'"
    return own if _alex_workbench_strict(conn) else f"({own} OR {alias}.owner_user_id IS NULL)"

def _alex_mail_scope(alias="e",channel="email"):
    account="mailbox_account_id" if channel=="email" else "wa_account_id"
    # Alex's unbound legacy mail remains accessible only in its explicitly
    # attributed owner history. Never use customer owner to infer mail owner.
    return f"""({alias}.sales_owner_user_id='usr_alex' AND
      ({alias}.{account} IS NULL OR EXISTS(
        SELECT 1 FROM user_channel_bindings b JOIN channel_accounts a ON a.id=b.account_id
        WHERE b.user_id='usr_alex' AND b.active=1 AND b.permission='owner'
          AND a.company_id='LANJING' AND a.channel='{channel}'
          AND b.account_id={alias}.{account})))"""

def _alex_event_scope(alias="e"):
    """Foreign mailbox provenance wins over current shared customer owner."""
    return f"""(
      NOT EXISTS(SELECT 1 FROM activity_attribution aa WHERE aa.event_id={alias}.id
        AND (COALESCE(aa.sales_owner_user_id,'usr_alex')<>'usr_alex'
          OR (aa.channel_account_id IS NOT NULL AND NOT EXISTS(
          SELECT 1 FROM user_channel_bindings b WHERE b.user_id='usr_alex' AND b.active=1
            AND b.permission='owner' AND b.account_id=aa.channel_account_id))))
      AND NOT EXISTS(SELECT 1 FROM email_inbound i WHERE i.event_id={alias}.id
        AND i.mailbox_account_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM user_channel_bindings b
        WHERE b.user_id='usr_alex' AND b.active=1 AND b.permission='owner' AND b.account_id=i.mailbox_account_id))
      AND NOT EXISTS(SELECT 1 FROM email_outbox o WHERE o.crm_event_id={alias}.id
        AND NOT COALESCE({_alex_mail_scope("o")},0=1))
      AND (COALESCE({alias}.source,'') NOT LIKE 'signed_manual_private:%'
           OR {alias}.source LIKE 'signed_manual_private:usr_alex:%'))"""

def _alex_task_scope(conn,alias="t"):
    assigned=f"({alias}.assigned_user_id IS NULL OR {alias}.assigned_user_id='usr_alex')"
    if not _alex_workbench_strict(conn):return assigned
    return assigned+f""" AND ({alias}.outbound_account_id IS NULL OR EXISTS(
        SELECT 1 FROM user_channel_bindings b WHERE b.user_id='usr_alex' AND b.active=1
        AND b.permission='owner' AND b.account_id={alias}.outbound_account_id))
      AND NOT EXISTS(SELECT 1 FROM email_outbox e WHERE e.task_id={alias}.id AND NOT COALESCE({_alex_mail_scope("e")},0=1))
      AND NOT EXISTS(SELECT 1 FROM whatsapp_outbox w WHERE w.task_id={alias}.id AND NOT COALESCE({_alex_mail_scope("w","whatsapp")},0=1))
      AND NOT EXISTS(SELECT 1 FROM events ev WHERE ev.id IN
        ({alias}.event_id,{alias}.source_event_id,{alias}.sent_event_id)
        AND NOT {_alex_event_scope("ev")})"""

def _alex_count_sql(conn):
    if not _alex_workbench_strict(conn):return COUNT_SQL
    return COUNT_SQL.replace("t.customer_id=c.id AND", "t.customer_id=c.id AND "+_alex_task_scope(conn)+" AND").replace("e.customer_id=c.id", "e.customer_id=c.id AND "+_alex_event_scope("e"))

def retained_research_backlog(conn, *,as_of=None):
    """Visible, read-only auto-lane backlog without mislabelling overdue."""
    stamp=(as_of or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    types=",".join("?" for _ in RETAINED_RESEARCH_TYPES)
    scope=_alex_customer_scope(conn)+" AND "+_alex_task_scope(conn)
    rows=[dict(x) for x in conn.execute(
        f"""SELECT t.id,t.task_type,t.action,t.due_date,t.processing_state,
                  t.attempt_index,t.last_worker_at,c.name customer_name
            FROM tasks t JOIN customers c ON c.id=t.customer_id
            WHERE t.status='open' AND t.task_type IN ({types})
              AND t.processing_state IN ('research_due','research_retry')
              AND COALESCE(t.worker_state,'')<>'needs_human'
              AND COALESCE(c.merged_into,'')='' AND c.excluded=0
              AND {scope}
            ORDER BY t.due_date,t.id""",RETAINED_RESEARCH_TYPES)]
    paused=conn.execute(f"""SELECT COUNT(*),COALESCE(SUM(CASE WHEN t.due_date<=? THEN 1 ELSE 0 END),0)
        FROM tasks t JOIN customers c ON c.id=t.customer_id
        WHERE t.status='open' AND t.task_type IN ({types})
          AND t.processing_state='research_paused_no_new_evidence'
          AND COALESCE(t.worker_state,'')<>'needs_human'
          AND COALESCE(c.merged_into,'')='' AND c.excluded=0 AND {scope}""",
        (stamp,*RETAINED_RESEARCH_TYPES)).fetchone()
    due=sum(1 for r in rows if (r.get("due_date") or "")<=stamp)
    used=conn.execute(f"""SELECT COUNT(*) FROM tasks t JOIN customers c ON c.id=t.customer_id
        WHERE {scope} AND t.task_type IN ('lanjing_existing_contact_replacement',
        'lanjing_existing_country_research','lanjing_existing_entity_check',
        'lanjing_existing_product_application_research') AND substr(t.last_worker_at,1,10)=?""",(stamp[:10],)).fetchone()[0]
    cap=RETAINED_SCHEDULER.daily_max()
    # First 8 dynamically ranked executable jobs are a read-only preview,
    # NOT a cap on how many CRM Worker may execute during the day.
    next_up=[{"id":r["id"],"customer_id":r["customer_id"],
              "customer_name":r.get("name"),"customer_status":r.get("customer_status"),
              "task_type":r["task_type"],"action":r.get("action"),
              "processing_state":r.get("processing_state"),"due_date":r.get("due_date")}
             for r in RETAINED_SCHEDULER.choose(
                 conn,now=stamp,limit=8,history_signals={},owner_user_id="usr_alex" if _alex_workbench_strict(conn) else None)
             if r["id"] in {x["id"] for x in rows}]
    # Actual commercial output is separate from "work was attempted".
    done_today=conn.execute(
        f"""SELECT COUNT(*) FROM tasks t JOIN customers c ON c.id=t.customer_id WHERE {scope} AND substr(t.last_worker_at,1,10)=?
             AND t.status='done' AND t.task_type IN (?,?)""",
        (stamp[:10],*RETAINED_RESEARCH_TYPES)).fetchone()[0]
    confirmed_today=conn.execute(
        f"""SELECT COUNT(*) FROM contacts k JOIN customers c ON c.id=k.customer_id WHERE {_alex_customer_scope(conn)} AND substr(k.verified_at,1,10)=?
             AND k.source LIKE 'Agent官网研究:%' AND k.verify_result='通过'
             AND k.is_do_not_send=0 AND k.email_mx=1""",
        (stamp[:10],)).fetchone()[0]
    drafts_today=conn.execute(
        f"""SELECT COUNT(*) FROM email_outbox e WHERE substr(e.created_at,1,10)=?
             AND e.status='awaiting_approval' AND e.review_held_at IS NULL AND {_alex_mail_scope("e") if _alex_workbench_strict(conn) else "1=1"}""",(stamp[:10],)).fetchone()[0]
    sent_today=conn.execute(
        f"""SELECT COUNT(*) FROM email_outbox e WHERE substr(e.sent_at,1,10)=?
             AND e.status='sent' AND {_alex_mail_scope("e") if _alex_workbench_strict(conn) else "1=1"}""",(stamp[:10],)).fetchone()[0]
    return {
        "total":len(rows),"due_now":due,"paused_evidence_watch":paused[0],"periodic_recheck_due":paused[1],
        "waiting_retry":sum(r["processing_state"]=="research_retry" for r in rows),
        "not_started":sum(not r.get("last_worker_at") for r in rows),
        "worked_today":used,"daily_budget":cap,
        "budget_exhausted":False,"no_daily_task_cap":True,
        "research_completed_today":done_today,
        "official_contacts_verified_today":confirmed_today,
        "approval_drafts_created_today":drafts_today,
        "emails_sent_today":sent_today,
        "items":rows[:8],"next_priority_jobs":next_up,
        "not_human_overdue":True,
    }


# ---------------------------------------------------------------- 工作台 (UP-03)
def workbench(conn, today: Optional[str] = None,
              wa_in_hours: bool = True, wa_window: bool = True, *, compact: bool = False) -> dict:
    today = today or datetime.date.today().isoformat()
    base = f"""
      SELECT t.id, t.customer_id, t.opportunity_id, t.action, t.due_date, t.kind, t.priority, t.note,
             t.status, t.is_send, t.task_type, t.inferred_task_type, t.auto_policy,
             t.requires_approval, t.processing_state, t.next_worker_at, t.worker_state,
             t.claimed_by, t.claimed_at, t.lease_until, t.updated_at task_updated_at,
             c.name customer_name, c.country, c.priority customer_priority,
             c.status customer_status, c.excluded,
             CASE WHEN COALESCE(t.note,'') LIKE '【系统高风险异常待处理】%' THEN 1 ELSE 0 END is_p1_attention,
             (SELECT pv.conclusion FROM p1_verifications pv WHERE pv.task_id=t.id ORDER BY pv.checked_at DESC,pv.id DESC LIMIT 1) p1_latest_conclusion,
             (SELECT pv.checked_at FROM p1_verifications pv WHERE pv.task_id=t.id ORDER BY pv.checked_at DESC,pv.id DESC LIMIT 1) p1_latest_checked_at,
             (SELECT pv.checked_by FROM p1_verifications pv WHERE pv.task_id=t.id ORDER BY pv.checked_at DESC,pv.id DESC LIMIT 1) p1_latest_checked_by,
             (SELECT k.email FROM contacts k WHERE k.customer_id=c.id AND k.is_primary=1 LIMIT 1) primary_email,
             (SELECT k.email FROM contacts k WHERE k.customer_id=c.id AND k.is_fallback=1 LIMIT 1) fallback_email
      FROM tasks t JOIN customers c ON c.id=t.customer_id
      WHERE t.status='open' AND COALESCE(c.merged_into,'')=''
        AND COALESCE(t.task_type,'')<>'lanjing_pool_research'
        AND NOT (t.task_type IN
              ('lanjing_existing_contact_replacement',
               'lanjing_existing_country_research',
               'lanjing_existing_entity_check',
               'lanjing_existing_product_application_research')
            AND t.processing_state IN ('research_due','research_retry','contact_verify_cooldown','research_paused_no_new_evidence')
            AND COALESCE(t.worker_state,'')<>'needs_human')
        AND {_alex_customer_scope(conn)} AND {_alex_task_scope(conn)}
        AND NOT EXISTS (
          SELECT 1 FROM email_outbox eo
          WHERE eo.task_id=t.id
            AND eo.status IN ('draft','awaiting_approval','approved','scheduled','sending')
        )
        AND NOT EXISTS (
          SELECT 1 FROM whatsapp_outbox wo
          WHERE wo.task_id=t.id
            AND wo.status IN ('draft','awaiting_approval','approved','scheduled','sending','awaiting_confirmation')
        )
    """

    def bucket(extra, args=()):
        rows = [dict(r) for r in conn.execute(base + extra, args)]
        for row in rows:
            row["opportunity_context"] = OPS.task_opportunity_context(
                conn, row.get("opportunity_id"), customer_id=row.get("customer_id")
            )
        return rows

    # Human action buckets omit tasks already represented by an active Outbox
    # approval, avoiding duplicate action cards. The *business plan timeline*
    # must retain those scheduled review milestones, however: an awaiting
    # initial outreach approval is real planned work, not an empty week.
    planned_base = base.split(
        "        AND NOT EXISTS (\n          SELECT 1 FROM email_outbox eo", 1
    )[0]
    # Email Outbox, not task creation time, governs the displayed approval
    # and scheduled-send timeline. Projection only: no task/outbox writes.
    planned_base = planned_base.replace(
        "SELECT t.id,",
        """SELECT plan_mail.status email_outbox_status,
                  plan_mail.review_held_at email_review_held_at,
                  plan_mail.approval_status email_approval_status,
                  plan_mail.send_at_beijing email_send_at_beijing,
                  plan_mail.delivery_status email_delivery_status,
                  plan_mail.needs_attention email_needs_attention,
                  plan_mail.sent_at email_sent_at,
                  t.id,""", 1)
    planned_base = planned_base.replace(
        "FROM tasks t JOIN customers c ON c.id=t.customer_id",
        """FROM tasks t JOIN customers c ON c.id=t.customer_id
           LEFT JOIN email_outbox plan_mail ON plan_mail.id = (
               SELECT e.id FROM email_outbox e WHERE e.task_id=t.id
               ORDER BY e.created_at DESC,e.id DESC LIMIT 1
           )""", 1)
    plan_due = """CASE WHEN plan_mail.status IN ('scheduled','sending','failed','delivery_unconfirmed','sent','sent_archive_failed')
                       AND COALESCE(plan_mail.send_at_beijing,'')<>''
                  THEN plan_mail.send_at_beijing ELSE t.due_date END"""
    planned_base = planned_base.replace(
        "SELECT plan_mail.status email_outbox_status,",
        f"SELECT {plan_due} plan_due_date,\n              plan_mail.status email_outbox_status,", 1)
    def planned_bucket(extra, args=()):
        rows = [dict(r) for r in conn.execute(planned_base + extra, args)]
        for row in rows:
            row["opportunity_context"] = OPS.task_opportunity_context(
                conn, row.get("opportunity_id"), customer_id=row.get("customer_id")
            )
            row["email_schedule_grace_minutes"] = SCHEDULED_OVERDUE.GRACE_MINUTES
            row["effective_processing_state"] = (row.get("email_outbox_status")
                                                  or row.get("processing_state"))
            send_time = _d(row.get("email_send_at_beijing"))
            row["email_schedule_overdue"] = bool(
                row.get("email_outbox_status") == "scheduled"
                and row.get("email_delivery_status") != "smtp_presend_retry_pending"
                and not row.get("email_sent_at")
                and send_time and send_time <= (
                    datetime.datetime.now() - datetime.timedelta(
                        minutes=SCHEDULED_OVERDUE.GRACE_MINUTES
                    )
                )
            )
        return rows

    # Legacy XLSX imports used 00:00 as a date-only placeholder.  Those rows
    # are planning notes rather than executable appointments, so they must not
    # inflate the actionable overdue/today/soon queues.  Keep the records in
    # the database; only hide them from time-sensitive workbench buckets.
    real_schedule = "AND substr(t.due_date, 12, 5)<>'00:00' "
    reply_marker = "【客户新回复待处理】%"
    normal_action = "AND COALESCE(t.note,'') NOT LIKE ? "
    # Technical freezes belong to diagnostics/notifications, not to the
    # customer's business plan. Otherwise Today makes a watchdog stop look like
    # an unhandled customer action even though Worker cannot claim the task.
    business_state = "AND COALESCE(t.processing_state,'')<>'loop_frozen' "
    # V2 prospect investigation is a Worker lifecycle, including
    # research_review/needs_human. Its original due_date is a research
    # trigger, NOT a customer-facing commercial action deadline. Keep the
    # raw task open and its audit history in the research queue; never count
    # it again in “真实推进·逾期/今日/即将到期/未排期”.
    commercial_action = ("AND COALESCE(t.task_type,'') NOT IN ('prospect_business_research_v2','prospect_post_promotion_v3') "
        "AND COALESCE(t.processing_state,'') NOT IN ('awaiting_email_approval','awaiting_followup_approval','awaiting_sent_followup_review','awaiting_scheduled_send') ")

    reply_pending = bucket(
        "AND t.kind='action' AND COALESCE(t.note,'') LIKE ? ORDER BY t.created_at DESC,t.id DESC LIMIT 300",
        (reply_marker,),
    )
    # Main workbench buckets contain only concrete executable actions.  A
    # follow_up row is cadence/review metadata; when it becomes due the Agent
    # must first verify reply/bounce/new value and then convert the outcome into
    # a real action (or waiting/closed).  Never surface raw follow_up rows as
    # “真实推进”.
    overdue = bucket("AND t.kind='action' AND COALESCE(t.due_date,'')<>'' "
                     + normal_action + commercial_action + real_schedule + "AND t.due_date < ? "
                     "ORDER BY t.due_date LIMIT 300", (reply_marker, today + " 00:00"))
    due_today = bucket("AND t.kind='action' " + normal_action + commercial_action + real_schedule
                       + "AND t.due_date >= ? AND t.due_date < ? "
                       "ORDER BY t.due_date LIMIT 300", (reply_marker, today + " 00:00", today + " 23:59"))
    soon = bucket("AND t.kind='action' " + normal_action + commercial_action + real_schedule
                  + "AND t.due_date >= ? AND t.due_date < ? "
                  "ORDER BY t.due_date LIMIT 300",
                  (reply_marker, today + " 23:59", (datetime.date.fromisoformat(today)
                                      + datetime.timedelta(days=7)).isoformat()))
    undated = bucket("AND t.kind='action' AND COALESCE(t.due_date,'')='' "
                     + normal_action + commercial_action + "ORDER BY t.id LIMIT 300", (reply_marker,))

    # Scheduled email milestones have separate read-only counts. Pending
    # approval, completed mail and held drafts do not enter commercial plans.
    planned_today = planned_bucket(
        "AND t.kind IN ('action','follow_up','waiting') " + normal_action + business_state + real_schedule
        + "AND NOT (plan_mail.review_held_at IS NOT NULL AND plan_mail.status IN ('draft','awaiting_approval')) "
        + "AND COALESCE(plan_mail.status,'') NOT IN ('draft','awaiting_approval','approved','cancelled','sent','sent_archive_failed') "
        + "AND NOT (plan_mail.id IS NULL AND COALESCE(t.processing_state,'') IN ('awaiting_email_approval','awaiting_followup_approval','awaiting_sent_followup_review')) "
        + f"AND {plan_due} >= ? AND {plan_due} < ? "
          f"ORDER BY {plan_due},t.id LIMIT 500",
        (reply_marker, today + " 00:00", today + " 23:59"),
    )
    planned_soon = planned_bucket(
        "AND t.kind IN ('action','follow_up','waiting') " + normal_action + business_state + real_schedule
        + "AND NOT (plan_mail.review_held_at IS NOT NULL AND plan_mail.status IN ('draft','awaiting_approval')) "
        + "AND COALESCE(plan_mail.status,'') NOT IN ('draft','awaiting_approval','approved','cancelled','sent','sent_archive_failed') "
        + "AND NOT (plan_mail.id IS NULL AND COALESCE(t.processing_state,'') IN ('awaiting_email_approval','awaiting_followup_approval','awaiting_sent_followup_review')) "
        + f"AND {plan_due} > ? AND {plan_due} < ? "
          f"ORDER BY {plan_due},t.id LIMIT 500",
        (
            reply_marker,
            today + " 23:59",
            (datetime.date.fromisoformat(today) + datetime.timedelta(days=7)).isoformat(),
        ),
    )

    scheduled_today=[r for r in planned_today if r.get("email_outbox_status") in ("scheduled","sending")]
    scheduled_soon=[r for r in planned_soon if r.get("email_outbox_status") in ("scheduled","sending")]
    planned_today=[r for r in planned_today if r.get("email_outbox_status") not in ("scheduled","sending")]
    planned_soon=[r for r in planned_soon if r.get("email_outbox_status") not in ("scheduled","sending")]

    # A successful research pass can defer its next review without creating
    # commercial output. Display that pass separately from pending work.
    processed_today = bucket(
        """AND t.task_type='contact_research'
           AND EXISTS (
             SELECT 1 FROM change_log cl
             WHERE cl.entity='tasks' AND cl.entity_id=t.id
               AND cl.field='due_date' AND cl.actor='task_worker'
               AND cl.reason LIKE 'General Task Worker：联系人研究顺延%'
               AND cl.changed_at>=? AND cl.changed_at<?
           )
           ORDER BY t.last_worker_at DESC,t.id DESC LIMIT 200""",
        (today + " 00:00:00", today + " 23:59:59"),
    )
    for row in processed_today:
        audit = conn.execute(
            """SELECT changed_at,reason FROM change_log
               WHERE entity='tasks' AND entity_id=? AND field='due_date'
                 AND actor='task_worker'
                 AND reason LIKE 'General Task Worker：联系人研究顺延%'
                 AND changed_at>=? AND changed_at<?
               ORDER BY id DESC LIMIT 1""",
            (row["id"], today + " 00:00:00", today + " 23:59:59"),
        ).fetchone()
        row["processed_at"] = audit["changed_at"]
        row["processing_result"] = audit["reason"].split("；", 1)[-1]

    # 领英联系：额外聚合所有已经进入 LinkedIn/领英触达阶段的 open task。
    # 这是一个聚合视图，不从 overdue/due_today/soon 等原分桶移除，
    # 这样既方便集中处理领英，也不会丢失原本的时效提醒。
    linkedin = bucket(
        "AND COALESCE(t.note,'') LIKE '%【LinkedIn AI准备】%' "
        "AND (COALESCE(t.note,'') LIKE '%AI文案来源=Provider%' OR COALESCE(t.note,'') LIKE '%AI文案来源=Agent%') "
        "AND ((t.kind IN ('action','follow_up') AND ("
        "          lower(COALESCE(t.action,'')) LIKE '%linkedin%' "
        "       OR COALESCE(t.action,'') LIKE '%领英%' "
        "       OR lower(COALESCE(t.note,'')) LIKE '%linkedin.com%' "
        "       OR COALESCE(t.note,'') LIKE '%领英%')) "
        "     OR (t.kind='waiting' AND ("
        "          lower(COALESCE(t.action,'')) LIKE '通过linkedin联系%' "
        "       OR COALESCE(t.action,'') LIKE '通过领英联系%'))) "
        "ORDER BY CASE WHEN COALESCE(t.due_date,'')='' THEN 1 ELSE 0 END, t.due_date, "
        "CASE c.priority WHEN 'A' THEN 0 WHEN 'A-' THEN 1 WHEN 'B+' THEN 2 WHEN 'B' THEN 3 WHEN 'C' THEN 4 ELSE 5 END, t.id LIMIT 300"
    )
    for row in linkedin:
        text = f"{row.get('note') or ''} {row.get('action') or ''}"
        m = re.search(r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/[^\s<>'\"]+", text, re.I)
        row['linkedin_url'] = m.group(0).rstrip('.,);]') if m else None
    # Unscheduled work that can be researched now.  Paused/excluded customers
    # stay out of this actionable panel even if an old open task remains.
    ready = bucket("AND t.kind='action' AND COALESCE(t.due_date,'')='' "
                   + normal_action + commercial_action +
                   "AND c.excluded=0 AND c.status NOT IN ('暂停','不再开发','无效联系人') "
                   "ORDER BY CASE c.priority WHEN 'A' THEN 0 WHEN 'A-' THEN 1 "
                   "WHEN 'B+' THEN 2 WHEN 'B' THEN 3 WHEN 'C' THEN 4 ELSE 5 END, t.id LIMIT 300",
                   (reply_marker,))
    # Prospect Discovery promotion intentionally does not persist a fake "开发准备"
    # task.  New customers still need to surface in the workbench, so expose a
    # read-only virtual ready row until a real actionable task exists.
    ready_customer_ids = {r["customer_id"] for r in ready}
    for row in conn.execute(
        f"""SELECT c.id customer_id,c.name customer_name,c.country,c.priority customer_priority,
                  c.status customer_status,c.excluded
           FROM customers c
           WHERE c.excluded=0 AND COALESCE(c.merged_into,'')=''
             AND {_alex_customer_scope(conn)}
             AND c.status IN ('待背调','背调中')
             AND NOT EXISTS (
               SELECT 1 FROM tasks t
               WHERE t.customer_id=c.id AND t.status='open'
                 AND t.kind IN ('action','follow_up','waiting')
             )
           ORDER BY CASE c.priority WHEN 'A' THEN 0 WHEN 'A-' THEN 1
                    WHEN 'B+' THEN 2 WHEN 'B' THEN 3 WHEN 'C' THEN 4 ELSE 5 END,
                    c.id
           LIMIT 300"""
    ).fetchall():
        d = dict(row)
        if d["customer_id"] in ready_customer_ids:
            continue
        d.update({
            "id": None,
            "action": "继续客户背调，确认联系人、采购相关性和首轮开发准备",
            "due_date": None,
            "kind": "action",
            "priority": d.get("customer_priority"),
            "note": "【动态工作台】客户处于待背调/背调中且暂无 open 推进任务",
            "status": "virtual",
            "virtual": True,
            "is_p1_attention": 0,
            "p1_latest_conclusion": None,
            "p1_latest_checked_at": None,
            "p1_latest_checked_by": None,
            "primary_email": None,
            "fallback_email": None,
            "opportunity_id": None,
            "opportunity_context": None,
        })
        ready.append(d)
    info = bucket("AND t.kind='info' ORDER BY t.id LIMIT 300")
    # 等待依赖：当前动作已完成，但仍在等客户回复、供应商资料或其他外部输入。
    # 保持 task.status=open 以保留任务生命周期，但绝不进入可执行待办桶。
    waiting = bucket("AND t.kind='waiting' ORDER BY CASE WHEN COALESCE(t.due_date,'')='' THEN 1 ELSE 0 END, t.due_date, t.id LIMIT 300")

    # 该跟进：在等回复且已到节奏节点；已有审批/排程或明确未来任务时不重复生成自动待办
    # The compact API strips derived customer counters anyway. Avoid the
    # expensive per-customer correlated ownership/count subqueries entirely.
    customer_projection = "c.*" if compact else f"c.*, {_alex_count_sql(conn)}"
    follow = []
    for r in conn.execute(
        f"SELECT {customer_projection} FROM customers c "
        "WHERE c.excluded=0 AND COALESCE(c.merged_into,'')='' "
        f"AND {_alex_customer_scope(conn)} "
        "AND c.status IN ('已发邮件','已发WhatsApp','已双渠道发送') "
        "AND NOT EXISTS (SELECT 1 FROM email_outbox eo WHERE eo.customer_id=c.id AND eo.status IN ('draft','awaiting_approval','approved','scheduled','sending')) "
        "AND NOT EXISTS (SELECT 1 FROM whatsapp_outbox wo WHERE wo.customer_id=c.id AND wo.status IN ('draft','awaiting_approval','approved','scheduled','sending')) "
        "AND NOT EXISTS (SELECT 1 FROM tasks ft WHERE ft.customer_id=c.id AND ft.status='open' "
        "AND ft.kind IN ('action','follow_up','waiting'))"
    ):
        e = enrich(dict(r))
        if e["need_followup"]:
            follow.append(e)
    follow.sort(key=lambda x: -(x["days_since_last"] or 0))

    # 长期未联系（有触达但超过 30 天）
    stale = [e for e in follow if (e["days_since_last"] or 0) >= 30]

    # 现在可发 WhatsApp（到点 × 当地工作时间 × 已过 WA 时刻 × 当地今天未触达）
    wa = wa_due(conn, in_hours=wa_in_hours, wa_window=wa_window, compact=compact)
    worker_research = retained_research_backlog(conn)
    # Re-project the day on every read without creating/restarting real
    # business tasks. Do not equate actionable queue entries with a promise
    # to finish all of them before midnight.
    total_plan_today=len(planned_today)+worker_research["due_now"]

    # 顶部只提示「现在需要真实推进」的客户，并按客户去重。
    # followup/stale 是节奏建议，不是正式待办；waiting/info/未来排期也不制造待办压力。
    actionable_customers = {
        x["customer_id"] for x in reply_pending + overdue + due_today + ready
    }

    return {
        "date": today,
        "reply_pending": reply_pending,
        "overdue": overdue,
        "due_today": due_today,
        "planned_today": planned_today,
        "scheduled_today": scheduled_today,
        "scheduled_soon": scheduled_soon,
        "processed_today": processed_today,
        "today_work_plan": {
            "total":total_plan_today,
            "commercial_nodes":len(planned_today),
            "auto_research_eligible":worker_research["due_now"],
            "auto_priority_preview":worker_research["next_priority_jobs"],
            "meaning":"currently_schedulable_not_guaranteed_completion",
            "read_only":True,
        },
        "worker_research_backlog": worker_research,
        "planned_soon": planned_soon,
        "soon": soon,
        "undated": undated,
        "linkedin": linkedin,
        "ready": ready,
        "info": info,
        "waiting": waiting,
        "followup": follow[:200],
        "stale": stale[:200],
        "wa": wa,
        "counts": {
            "reply_pending": len(reply_pending), "overdue": len(overdue), "due_today": len(due_today), "soon": len(soon),
            "planned_today": len(planned_today), "planned_soon": len(planned_soon),
            "scheduled_today":len(scheduled_today),"scheduled_soon":len(scheduled_soon),
            "processed_today": len(processed_today),
            "today_work_plan_total":total_plan_today,
            "today_work_plan_auto":worker_research["due_now"],
            "worker_research_backlog": worker_research["total"],
            "worker_research_due_now": worker_research["due_now"],
            "undated": len(undated), "info": len(info), "waiting": len(waiting),
            "linkedin": len(linkedin), "ready": len(ready),
            "followup": len(follow), "stale": len(stale),
            "actionable_customers": len(actionable_customers),
            "wa_now": len(wa["items"]), "wa_no_tz": len(wa["no_tz"]),
        },
    }


def _agent_activity_entity_label(item: dict) -> str | None:
    label = " ".join(str(item.get("entity_label") or "").split()).strip()
    domain = str(item.get("entity_domain") or "").strip().lower()
    if label and PDS.company_identity_quality(label, domain).get("suspicious"):
        return (domain + "（主体名待核验）") if domain else "主体名待核验"
    return label or None


def _agent_activity_summary(entity: str, reason: str) -> str:
    reason = str(reason or "").strip()
    if entity == "prospect_candidates":
        if reason == "Agent review-triage 自动转低频/延期":
            return "潜客自动暂缓：等待后续复核"
        if reason == "Agent review-triage 自动淘汰":
            return "潜客自动淘汰：官网/Provider 证据判定为非目标"
        if reason.startswith("WA 注册核验完成"):
            return "官方 WhatsApp 已验证，重新进入自动开发"
    if entity == "prospect_contacts" and "WA Bridge 确认注册" in reason:
        return "官方联系方式已确认 WhatsApp 注册，仅作为转介入口"
    if entity == "email_followup_generation" and reason.startswith("半自动跟进待办"):
        return "已生成半自动跟进分析，等待形成待审批草稿"
    if entity == "email_outbox" and reason.startswith("半自动跟进生成，来源待办"):
        return "已生成半自动跟进草稿，等待人工审批"
    if entity == "task_gates":
        if "Gate Recovery" in reason:
            return "联系方式恢复仍受阻，已安排下次自动复核"
        if "Gate 建立" in reason:
            return "已建立联系方式恢复门禁，避免无效重复触达"
    if entity == "email_reply_analysis":
        if reason.startswith("用户补充业务观点后重新AI分析"):
            return "已结合你的补充观点重新分析客户回复"
        if reason.startswith("AI分析客户回复"):
            return "已完成客户回复 AI 分析，等待人工复核"
    if entity == "customers":
        if reason == "customer-lifecycle-v1: active_outbound_dispatch":
            return "客户已进入外发处理阶段"
        if reason == "customer-lifecycle-v1: open_waiting_reply_task":
            return "客户已进入等待回复阶段"
    if entity == "tasks" and reason.startswith("customer-cadence-v2: 自动补齐客户跟进周期"):
        suffix = reason.split("客户跟进周期", 1)[-1].strip()
        return f"已补齐客户跟进计划 {suffix}".strip()
    return reason


def agent_daily_activity(conn, date: Optional[str] = None, limit: int = 30) -> dict:
    """Read-only summary of business changes made inside background Orchestrator runs.

    A row counts as automatic Agent work only when change_log.worker_run_id is
    present. This deliberately excludes manual web/user actions and ad-hoc agent
    edits outside the background orchestrator.
    """
    day = date or datetime.date.today().isoformat()
    try:
        day_obj = datetime.date.fromisoformat(day)
    except ValueError as exc:
        raise ValueError("date must be YYYY-MM-DD") from exc
    next_day = (day_obj + datetime.timedelta(days=1)).isoformat()
    cap = max(1, min(int(limit), 100))

    import database_access as DB_ACCESS
    # A materializer bug logged status NULL->open each tick for the SAME
    # cancelled task. The audit stays immutable, but it is not new work.
    phantom_sql = DB_ACCESS.sql_for(
        conn,
        sqlite="""entity='tasks' AND field='status'
             AND old_value IS NULL AND new_value='open'
             AND actor='opportunity_task_worker'
             AND reason LIKE 'opportunity-task-materializer-%'
             AND EXISTS (SELECT 1 FROM tasks t WHERE t.id=change_log.entity_id
               AND t.created_at < datetime(change_log.changed_at,'-60 seconds'))""",
        pg="""entity='tasks' AND field='status'
             AND old_value IS NULL AND new_value='open'
             AND actor='opportunity_task_worker'
             AND reason LIKE 'opportunity-task-materializer-%'
             AND EXISTS (SELECT 1 FROM tasks t WHERE t.id=change_log.entity_id
               AND CASE WHEN pg_input_is_valid(change_log.changed_at,'timestamp')
                        THEN t.created_at < to_char(change_log.changed_at::timestamp - interval '60 seconds', 'YYYY-MM-DD HH24:MI:SS')
                        ELSE FALSE END)""",
    )
    phantom_materializer_logs = conn.execute(
        f"""SELECT COUNT(*) n FROM change_log
            WHERE {phantom_sql} AND changed_at>=? AND changed_at<?""",
        (day+" 00:00:00",next_day+" 00:00:00"),
    ).fetchone()["n"]

    # Retry backoff and engineering correction are genuine AUDIT records,
    # but they did not advance a customer or produce a usable sales draft.
    # Exclude them from "有效业务变更" KPIs without deleting the history.
    nonproductive_retry_sql = """entity='tasks' AND (
           reason LIKE 'General Task Worker：%Provider 失败，第%次自动重试%'
           OR actor='task_worker_4192_retry_recovery'
       )"""
    nonproductive_retry_logs = conn.execute(
        f"""SELECT COUNT(*) n FROM change_log WHERE {nonproductive_retry_sql}
             AND changed_at>=? AND changed_at<?""",
        (day+" 00:00:00",next_day+" 00:00:00"),
    ).fetchone()["n"]

    import database_access as DB_ACCESS
    fields_expr = DB_ACCESS.sql_for(
        conn,
        sqlite="GROUP_CONCAT(DISTINCT field)",
        pg="STRING_AGG(DISTINCT field, ',')",
    )
    trans_expr = DB_ACCESS.sql_for(
        conn,
        sqlite="GROUP_CONCAT(COALESCE(field,'') || char(31) || COALESCE(old_value,'') || char(31) || COALESCE(new_value,''), char(30))",
        pg="STRING_AGG(COALESCE(field,'') || chr(31) || COALESCE(old_value,'') || chr(31) || COALESCE(new_value,''), chr(30))",
    )
    grouped = [
        dict(r) for r in conn.execute(
            f"""SELECT worker_run_id,entity,entity_id,
                      COALESCE(NULLIF(trim(actor),''),'system') actor,
                      COALESCE(NULLIF(trim(reason),''),'') reason,
                      MIN(changed_at) first_at,MAX(changed_at) last_at,
                      COUNT(*) field_changes,
                      {fields_expr} fields,
                      {trans_expr} transitions
               FROM change_log
               WHERE trim(COALESCE(worker_run_id,''))<>''
                 AND changed_at>=? AND changed_at<?
                 AND NOT ({phantom_sql})
                 AND NOT ({nonproductive_retry_sql})
               GROUP BY worker_run_id,entity,entity_id,
                        COALESCE(NULLIF(trim(actor),''),'system'),
                        COALESCE(NULLIF(trim(reason),''),'')
               ORDER BY last_at DESC,entity,entity_id""",
            (day + " 00:00:00", next_day + " 00:00:00"),
        )
    ]

    # An incident repeatedly created an opportunity_research_company task
    # and wrongly closed it because a historical customer reply existed.
    # Leave the immutable change_log intact, but do not present that churn
    # as completed useful Agent work. Count it separately for transparency.
    # Threshold >=3 tasks for one opportunity in a day avoids suppressing
    # ordinary single task corrections or genuine stage transitions.
    bad_research_rows = [
        dict(r) for r in conn.execute(
            """SELECT t.id,t.opportunity_id
                 FROM tasks t
                WHERE t.opportunity_id IS NOT NULL
                  AND t.task_type='opportunity_research_company'
                  AND t.status='done' AND t.created_at>=? AND t.created_at<?
                  AND EXISTS (
                     SELECT 1 FROM change_log l
                      WHERE l.entity='tasks' AND l.entity_id=t.id
                        AND l.field='status' AND l.actor='task_worker'
                        AND l.reason LIKE 'General Task Worker：客户已真实回复%'
                  )""",
            (day+" 00:00:00",next_day+" 00:00:00"),
        )
    ]
    churn_by_opportunity: dict[str,list[str]] = {}
    for row in bad_research_rows:
        churn_by_opportunity.setdefault(row["opportunity_id"],[]).append(row["id"])
    invalid_task_ids = {
        task_id for ids in churn_by_opportunity.values()
        if len(ids)>=3 for task_id in ids
    }
    audit_grouped_count=(len(grouped)+int(phantom_materializer_logs or 0)
                         +int(nonproductive_retry_logs or 0))
    invalid_log_items=[
        item for item in grouped
        if item.get("entity")=="tasks" and item.get("entity_id") in invalid_task_ids
    ]
    grouped=[
        item for item in grouped
        if not (item.get("entity")=="tasks" and item.get("entity_id") in invalid_task_ids)
    ]
    invalid_field_changes=sum(int(item.get("field_changes") or 0) for item in invalid_log_items)

    entity_lookup = {
        "customers": ("SELECT id customer_id,name customer_name FROM customers WHERE id=?",),
        "contacts": (
            """SELECT c.id customer_id,c.name customer_name
               FROM contacts x JOIN customers c ON c.id=x.customer_id
               WHERE x.id=?""",
        ),
        "tasks": (
            """SELECT c.id customer_id,c.name customer_name,
                      x.opportunity_id,x.task_type,x.action task_action
               FROM tasks x JOIN customers c ON c.id=x.customer_id
               WHERE x.id=?""",
        ),
        "events": (
            """SELECT c.id customer_id,c.name customer_name
               FROM events x JOIN customers c ON c.id=x.customer_id
               WHERE x.id=?""",
        ),
        "quotes": (
            """SELECT c.id customer_id,c.name customer_name
               FROM quotes x JOIN customers c ON c.id=x.customer_id
               WHERE x.id=?""",
        ),
        "email_outbox": (
            """SELECT c.id customer_id,c.name customer_name,x.task_id
               FROM email_outbox x JOIN customers c ON c.id=x.customer_id
               WHERE x.id=?""",
        ),
        "email_followup_generation": (
            """SELECT c.id customer_id,c.name customer_name,
                       x.task_id,x.outbox_id followup_outbox_id,
                       '跟进草稿生成' entity_subtitle
               FROM email_followup_generation x
               JOIN customers c ON c.id=x.customer_id
               WHERE x.id=?""",
        ),
        "task_gates": (
            """SELECT c.id customer_id,c.name customer_name,x.task_id
               FROM task_gates x JOIN customers c ON c.id=x.customer_id
               WHERE x.id=?""",
        ),
        "email_reply_analysis": (
            """SELECT c.id customer_id,c.name customer_name,x.inbound_id
               FROM email_reply_analysis x JOIN customers c ON c.id=x.customer_id
               WHERE x.id=?""",
        ),
        "whatsapp_outbox": (
            """SELECT c.id customer_id,c.name customer_name
               FROM whatsapp_outbox x JOIN customers c ON c.id=x.customer_id
               WHERE x.id=?""",
        ),
        "prospect_candidates": (
            """SELECT NULL customer_id,NULL customer_name,
                      p.id prospect_id,p.company_name entity_label,p.domain entity_domain,
                      p.hold_reason entity_detail
               FROM prospect_candidates p WHERE p.id=?""",
        ),
        "prospect_contacts": (
            """SELECT NULL customer_id,NULL customer_name,
                      p.id prospect_id,p.company_name entity_label,p.domain entity_domain,
                      COALESCE(NULLIF(trim(x.name),''),NULLIF(trim(x.email),''),
                               NULLIF(trim(x.whatsapp),''),NULLIF(trim(x.phone),''),'官方联系人') entity_subtitle
               FROM prospect_contacts x JOIN prospect_candidates p ON p.id=x.candidate_id
               WHERE x.id=?""",
        ),
    }
    customer_cache: dict[tuple[str, str], dict | None] = {}
    affected_customers: set[str] = set()
    affected_entities: set[tuple[str, str]] = set()
    runs: set[str] = set()
    entity_counts: dict[str, int] = {}
    semantic_items: list[dict] = []
    semantic_index: dict[tuple, dict] = {}

    for item in grouped:
        key = (str(item.get("entity") or ""), str(item.get("entity_id") or ""))
        customer = None
        if key in customer_cache:
            customer = customer_cache[key]
        else:
            spec = entity_lookup.get(key[0])
            if spec:
                row = conn.execute(spec[0], (key[1],)).fetchone()
                customer = dict(row) if row else None
            customer_cache[key] = customer

        if customer:
            item.update(customer)
            if customer.get("customer_id"):
                affected_customers.add(customer["customer_id"])
        else:
            item["customer_id"] = None
            item["customer_name"] = None
        affected_entities.add(key)
        item["entity_label"] = _agent_activity_entity_label(item)

        fields = [x for x in str(item.get("fields") or "").split(",") if x]
        item["fields"] = fields
        transitions = [
            x for x in str(item.get("transitions") or "").split(chr(30)) if x
        ]
        item["summary"] = _agent_activity_summary(key[0], item.get("reason")) or (
            f"{key[0]} {key[1]} 自动更新 " + "、".join(fields[:4])
        )
        item["changed_at"] = item.get("last_at")
        runs.add(str(item.get("worker_run_id") or ""))

        reason = str(item.get("reason") or "")
        followup_task_id = str(item.get("task_id") or "").strip()
        is_followup_draft_component = bool(
            followup_task_id
            and (
                (
                    key[0] == "email_outbox"
                    and reason.startswith("半自动跟进生成，来源待办")
                )
                or (
                    key[0] == "email_followup_generation"
                    and str(item.get("followup_outbox_id") or "").strip()
                    and reason.startswith("半自动跟进待办")
                )
            )
        )
        if is_followup_draft_component:
            item["summary"] = "已生成半自动跟进草稿，等待人工审批"
            item["activity_kind"] = "followup_draft"
            item["entity_subtitle"] = "邮件跟进"

        opportunity_id = str(item.get("opportunity_id") or "").strip()
        if is_followup_draft_component:
            semantic_key = ("followup_draft", followup_task_id)
        elif key[0] == "tasks" and opportunity_id and (
            "opportunity-task-materializer-" in reason
            or "General Task Worker：客户已真实回复" in reason
        ):
            semantic_key = (
                "tasks:opportunity_state",
                opportunity_id,
                str(item.get("task_type") or ""),
                str(item.get("actor") or ""),
                reason,
                tuple(sorted(transitions)),
            )
        else:
            semantic_key = (
                key[0], key[1], str(item.get("actor") or ""),
                reason, tuple(sorted(transitions)),
            )
        existing = semantic_index.get(semantic_key)
        if existing is None:
            item["repeat_count"] = 1
            item["worker_run_ids"] = [str(item.get("worker_run_id") or "")]
            semantic_index[semantic_key] = item
            semantic_items.append(item)
        else:
            if semantic_key and semantic_key[0] == "followup_draft":
                existing["component_count"] = int(existing.get("component_count") or 1) + 1
            else:
                existing["repeat_count"] = int(existing.get("repeat_count") or 1) + 1
            run_id = str(item.get("worker_run_id") or "")
            if run_id and run_id not in existing["worker_run_ids"]:
                existing["worker_run_ids"].append(run_id)
            if str(item.get("first_at") or "") < str(existing.get("first_at") or ""):
                existing["first_at"] = item.get("first_at")
            if str(item.get("last_at") or "") > str(existing.get("last_at") or ""):
                existing["last_at"] = item.get("last_at")
                existing["changed_at"] = item.get("last_at")
                existing["worker_run_id"] = item.get("worker_run_id")

    for item in semantic_items:
        entity = str(item.get("entity") or "")
        entity_counts[entity] = entity_counts.get(entity, 0) + 1

    total_field_changes = conn.execute(
        """SELECT COUNT(*) n FROM change_log
           WHERE trim(COALESCE(worker_run_id,''))<>''
             AND changed_at>=? AND changed_at<?""",
        (day + " 00:00:00", next_day + " 00:00:00"),
    ).fetchone()["n"]
    audit_field_changes = int(total_field_changes or 0)
    total_field_changes = max(
        0,audit_field_changes-invalid_field_changes
        -int(phantom_materializer_logs or 0)
        -int(nonproductive_retry_logs or 0))
    raw_actions = len(grouped)
    total_actions = len(semantic_items)
    semantic_field_changes = sum(int(x.get("field_changes") or 0) for x in semantic_items)
    audit_run_count = conn.execute(
        """SELECT COUNT(DISTINCT worker_run_id) n FROM change_log
           WHERE trim(COALESCE(worker_run_id,''))<>''
             AND changed_at>=? AND changed_at<?""",
        (day + " 00:00:00", next_day + " 00:00:00"),
    ).fetchone()["n"]
    orchestrator = dict(conn.execute(
        """SELECT COUNT(*) total_runs,
                  SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) completed_runs,
                  SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) failed_runs,
                  SUM(CASE WHEN status='running' THEN 1 ELSE 0 END) running_runs,
                  MAX(started_at) latest_run_at
           FROM worker_orchestrator_runs
           WHERE requested_by='orchestrator_background'
             AND started_at>=? AND started_at<?""",
        (day + " 00:00:00", next_day + " 00:00:00"),
    ).fetchone())

    # The activity list above measures REAL business outcomes, not the Agent's
    # execution history. Keep a separate, bounded, read-only run log so a
    # successful no-change run does not disappear from the Today screen.
    # Never mix web/manual invocations into autonomous background activity.
    recent_run_rows = [dict(row) for row in conn.execute(
        """SELECT id,status,started_at,finished_at,completed_steps,
                  stopped_after,error
             FROM worker_orchestrator_runs
            WHERE requested_by='orchestrator_background'
              AND started_at>=? AND started_at<?
            ORDER BY started_at DESC,id DESC LIMIT 8""",
        (day + " 00:00:00", next_day + " 00:00:00"),
    )]
    recent_run_ids = {row["id"] for row in recent_run_rows}
    effective_by_run = {run_id: 0 for run_id in recent_run_ids}
    for item in semantic_items:
        run_id = str(item.get("worker_run_id") or "")
        if run_id in effective_by_run:
            effective_by_run[run_id] += 1
    recent_runs = [
        {
            "id": row["id"],
            "status": row["status"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "completed_steps": int(row["completed_steps"] or 0),
            "stopped_after": row["stopped_after"],
            "error": str(row["error"] or "")[:180] if row["status"] == "failed" else None,
            "effective_actions": effective_by_run[row["id"]],
        }
        for row in recent_run_rows
    ]

    return {
        "date": day,
        "scope": "background_orchestrator_activity",
        "read_only": True,
        "counts": {
            "actions": int(total_actions or 0),
            "raw_actions": int(raw_actions or 0),
            "suppressed_duplicate_actions": max(0, int(raw_actions or 0) - int(total_actions or 0)),
            "field_changes": int(semantic_field_changes or 0),
            "raw_field_changes": int(total_field_changes or 0),
            "invalid_loop_tasks_excluded": len(invalid_task_ids),
            "phantom_materializer_logs_excluded":
                int(phantom_materializer_logs or 0),
            "nonproductive_provider_retry_logs_excluded":
                int(nonproductive_retry_logs or 0),
            "invalid_loop_records_excluded": len(invalid_log_items),
            "invalid_loop_field_changes_excluded": invalid_field_changes,
            "audit_raw_actions": audit_grouped_count,
            "audit_raw_field_changes": audit_field_changes,
            "affected_customers": len(affected_customers),
            "affected_entities": len(affected_entities),
            "runs_with_changes": len(runs),
            "audit_runs_with_changes": int(audit_run_count or 0),
            "orchestrator_runs": int(orchestrator.get("total_runs") or 0),
            "completed_runs": int(orchestrator.get("completed_runs") or 0),
            "failed_runs": int(orchestrator.get("failed_runs") or 0),
            "running_runs": int(orchestrator.get("running_runs") or 0),
        },
        "latest_run_at": orchestrator.get("latest_run_at"),
        "recent_runs": recent_runs,
        "entity_counts": entity_counts,
        "items": semantic_items[:cap],
    }


# ---------------------------------------------------------------- 现在可发 WhatsApp
def _best_wa_contact(conn, cid: str) -> Optional[dict]:
    """挑一个最适合收 WhatsApp 的联系人：有 whatsapp 号 > 有电话 > 主联系人 > 备用 > 级别。"""
    row = conn.execute(
        """SELECT id, name, level, phone, whatsapp, email, is_primary, is_fallback
           FROM contacts WHERE customer_id=?
           ORDER BY (COALESCE(whatsapp,'')<>'') DESC, (COALESCE(phone,'')<>'') DESC,
                    is_primary DESC, is_fallback DESC,
                    (level IS NULL), level, id LIMIT 1""", (cid,)).fetchone()
    return dict(row) if row else None


def _touched_today_local(times: List[str], tz: str, local_date: str) -> bool:
    """这些（北京时间的）外发里，有没有一条落在客户当地 `local_date` 那天。"""
    for t in times:
        ld = local_of_bj(t, tz)
        if ld and ld[:10] == local_date:
            return True
    return False


def wa_due(conn, in_hours: bool = True, wa_window: bool = True,
           ref: Optional[datetime.datetime] = None, *, compact: bool = False) -> dict:
    """「现在就能发 WhatsApp」清单。

    口径四层：① 到点该跟进（cadence.due）② 有时区可算当地时间
             ③ 当地在工作时间（周一–五 09:00–17:00）④ 已过当地 WhatsApp 时刻（10:30）
             ⑤ 当地今天尚未触达。

    - `in_hours=False`：不限制时间窗口，凡「到点且今天未触达」都列出（只看该不该发）。
    - `wa_window=False`：只看在工作时间内，不要求已过 10:30。

    返回 items（现在可发）/ no_tz（缺时区无法判定）/ touched_today（今天已触达）/
    closed（当地不在窗口内）/ window / now_bj / counts。
    """
    customer_projection = "c.*" if compact else f"c.*, {_alex_count_sql(conn)}"
    cands = []
    for r in conn.execute(
        f"SELECT {customer_projection} FROM customers c "
        "WHERE c.excluded=0 AND COALESCE(c.merged_into,'')='' "
        f"AND {_alex_customer_scope(conn)} "
        "AND c.status IN ('已发邮件','已发WhatsApp','已双渠道发送')"
    ):
        e = enrich(dict(r))
        if e["need_followup"]:
            cands.append(e)

    # Every local "today" falls within this conservative Beijing-date
    # envelope (all IANA offsets, including date-line/DST transitions).
    # Avoid scanning unrelated old outbound history on each Today read.
    from zoneinfo import ZoneInfo
    bj_zone=ZoneInfo("Asia/Shanghai")
    instant=ref or datetime.datetime.now(bj_zone)
    if instant.tzinfo is None:
        instant=instant.replace(tzinfo=bj_zone)
    bj_date=instant.astimezone(bj_zone).date()
    lower=(bj_date-datetime.timedelta(days=2)).isoformat()
    upper=(bj_date+datetime.timedelta(days=3)).isoformat()
    outs: Dict[str, List[str]] = {}
    ids = [e["id"] for e in cands]
    if ids:
        qs = ",".join("?" * len(ids))
        for row in conn.execute(
                f"SELECT e.customer_id, e.occurred_at_bj FROM events e "
                f"WHERE e.direction='out' AND e.occurred_at_bj>=? AND e.occurred_at_bj<? "
                f"AND e.customer_id IN ({qs}) AND {_alex_event_scope('e') if _alex_workbench_strict(conn) else '1=1'}", [lower,upper,*ids]):
            outs.setdefault(row["customer_id"], []).append(row["occurred_at_bj"])

    items, no_tz, touched, closed = [], [], [], []
    for e in cands:
        tz = tz_for(e.get("country"), e.get("tz"))
        st = local_state(tz, ref) if tz else None
        if not st:
            no_tz.append(e)
            continue
        e["local"] = st
        e["send"] = send_plan(e.get("country"), e.get("tz"), ref=ref)
        e["touched_today"] = _touched_today_local(outs.get(e["id"], []), st["tz"], st["local_date"])
        if e["touched_today"]:
            touched.append(e)
            continue
        if in_hours and not st["in_hours"]:
            closed.append(e)
            continue
        if in_hours and wa_window and not st["wa_open"]:
            closed.append(e)
            continue
        e["contact"] = _best_wa_contact(conn, e["id"])
        items.append(e)

    items.sort(key=lambda x: ((x.get("priority") is None), x.get("priority") or "",
                              -(x.get("days_since_last") or 0)))
    return {
        "items": items,
        "no_tz": no_tz,
        "touched_today": touched,
        "closed": closed,
        "window": {"days": "周一–周五", "hours": "%02d:00–%02d:00" % WORK_WINDOW_HHMM,
                   "wa": "%02d:%02d" % WA_LOCAL_HHMM},
        "now_bj": bj_now_str(),
        "counts": {"now": len(items), "no_tz": len(no_tz),
                   "touched_today": len(touched), "outside": len(closed),
                   "due": len(cands)},
    }


# ---------------------------------------------------------------- 字段缺口 (UP-15)
GAP_FIELDS = [
    ("country", "国家"), ("priority", "优先级"), ("score", "评分"),
    ("customer_type", "客户类型"), ("size_match", "体量匹配"),
    ("domain", "官网域名"), ("tz", "时区"), ("region", "区域"),
]


def gaps(conn, field: str = "", limit: int = 300) -> dict:
    out = []
    valid_fields = {f for f, _ in GAP_FIELDS}
    for f, label in GAP_FIELDS:
        n = conn.execute(
            f"SELECT COUNT(*) FROM customers WHERE excluded=0 AND COALESCE(CAST({f} AS TEXT),'')=''"
        ).fetchone()[0]
        out.append({"field": f, "label": label, "missing": n,
                    "selected": f == field})
    if not field or field not in valid_fields:
        return {"fields": out}
    rows = [dict(r) for r in conn.execute(
        f"""SELECT c.id, c.name, c.country, c.priority, c.score, c.customer_type,
                   c.status, c.source_primary,
                   (SELECT COUNT(*) FROM events e WHERE e.customer_id=c.id) n_events
            FROM customers c
            WHERE c.excluded=0 AND COALESCE(CAST(c.{field} AS TEXT),'')=''
            ORDER BY c.priority ASC NULLS LAST, c.name LIMIT ?""", (limit,))]
    return {"field": field, "fields": out, "items": rows}


# ---------------------------------------------------------------- 重复主体 (UP-14)
def _norm(s: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", (s or "").lower())


GENERIC = r"\b(co|co\.,?ltd|ltd|limited|inc|llc|corp|corporation|company|gmbh|srl|s\.r\.l|"
GENERIC += r"spa|s\.p\.a|bv|nv|sa|as|a\.s|pty|plc|pvt|private|industries|industry|"
GENERIC += r"chemical|chemicals|chem|group|holdings|international|intl|trading|enterprise)\b"


def dup_candidates(conn, min_score: float = 0.72) -> List[dict]:
    """找疑似同一主体。评分基于规范名包含关系 + 词集合重合。"""
    rows = conn.execute(
        "SELECT id, name, norm_name, domain, country, priority, excluded, merged_into "
        "FROM customers WHERE COALESCE(merged_into,'')=''").fetchall()
    items = [dict(r) for r in rows]
    for it in items:
        it["_core"] = re.sub(GENERIC, " ", (it["name"] or "").lower())
        it["_core"] = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", it["_core"]).strip()
        it["_key"] = _norm(it["_core"])

    out = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            a, b = items[i], items[j]
            ka, kb = a["_key"], b["_key"]
            if not ka or not kb:
                continue
            score, why = 0.0, None
            if ka == kb:
                score, why = 0.99, "公司名去除通用词后完全一致"
            elif len(ka) >= 5 and len(kb) >= 5 and (ka in kb or kb in ka):
                score, why = 0.9, "一个是另一个的名称片段"
            else:
                ta = set(re.findall(r"[a-z]{3,}|[\u4e00-\u9fff]{2,}", ka))
                tb = set(re.findall(r"[a-z]{3,}|[\u4e00-\u9fff]{2,}", kb))
                if ta and tb:
                    jac = len(ta & tb) / len(ta | tb)
                    if jac >= 0.6:
                        score, why = jac, f"关键词重合 {round(jac*100)}%"
            if a["domain"] and b["domain"] and a["domain"] == b["domain"]:
                score, why = max(score, 0.95), "官网域名相同"
            if score >= min_score:
                out.append({"score": round(score, 3), "reason": why,
                            "a": {k: v for k, v in a.items() if not k.startswith("_")},
                            "b": {k: v for k, v in b.items() if not k.startswith("_")}})
    out.sort(key=lambda x: -x["score"])
    return out


# ---------------------------------------------------------------- 资料台账 (UP-10)
def dossier(conn, product: str = "", file_type: str = "", customer_id: str = "") -> dict:
    """按牌号 / 文件类型检索「给谁发过什么文件」。"""
    where, args = ["COALESCE(e.attachments,'') NOT IN ('','[]')"], []
    if customer_id:
        where.append("e.customer_id=?")
        args.append(customer_id)
    sql = f"""
      SELECT e.id, e.customer_id, c.name customer_name, e.channel, e.direction,
             e.event_type, e.occurred_at_bj, e.subject, e.attachments, e.related_products
      FROM events e JOIN customers c ON c.id=e.customer_id
      WHERE {' AND '.join(where)}
      ORDER BY e.occurred_at_bj DESC LIMIT 500
    """
    rows = [dict(r) for r in conn.execute(sql, args)]
    out = []
    for r in rows:
        try:
            files = json.loads(r["attachments"] or "[]")
        except Exception:
            files = [r["attachments"]]
        try:
            prods = json.loads(r["related_products"] or "[]")
        except Exception:
            prods = []
        for f in files:
            if not isinstance(f, str):
                continue
            if product and product.lower() not in " ".join(prods).lower() \
               and product.lower() not in f.lower():
                continue
            if file_type and file_type.lower() not in f.lower():
                continue
            out.append({"event_id": r["id"], "customer_id": r["customer_id"],
                        "customer_name": r["customer_name"], "file": f,
                        "channel": r["channel"], "direction": r["direction"],
                        "event_type": r["event_type"], "occurred_at_bj": r["occurred_at_bj"],
                        "products": prods})
    return {"total": len(out), "items": out[:400],
            "events_with_files": len(rows)}
