"""CRM V3 opportunity foundation and conservative next-action recommendations.

This module is intentionally additive. It does not mutate Prospect Discovery V2
candidates, scores, promotion rules, source ROI, email approval rules, or WhatsApp
approval rules.
"""
from __future__ import annotations

import datetime
import json
from typing import Any, Iterable

import services as SV
from db import IdGen, now_str
import customer_cadence_service as CCS

STAGES = (
    "new", "researching", "ready_to_contact", "contacted", "engaged", "qualified",
    "quote_sample", "trial", "negotiating", "won", "lost", "nurture",
)
STAGE_LABELS = {
    "new": "新商机",
    "researching": "背调中",
    "ready_to_contact": "待触达",
    "contacted": "已触达",
    "engaged": "已互动",
    "qualified": "需求已确认",
    "quote_sample": "报价/样品",
    "trial": "测试中",
    "negotiating": "商务推进",
    "won": "已成交",
    "lost": "已失单",
    "nurture": "长期培育",
}
PRIORITIES = ("high", "normal", "low")
CLOSED_STAGES = {"won", "lost"}
COMPANY_RESEARCH_RETRY_LIMIT = 2
CONTACT_RESEARCH_RETRY_LIMIT = 2
RESEARCH_RETRY_WINDOW_DAYS = 7



class OpportunityError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _row(conn, sql: str, args=()) -> dict | None:
    r = conn.execute(sql, args).fetchone()
    return dict(r) if r else None


def _decode(row: dict | None) -> dict | None:
    if not row:
        return None
    out = dict(row)
    try:
        out["product_codes"] = json.loads(out.pop("product_codes_json") or "[]")
    except (TypeError, json.JSONDecodeError):
        out["product_codes"] = []
        out.pop("product_codes_json", None)
    out["stage_label"] = STAGE_LABELS.get(out.get("stage"), out.get("stage"))
    out["is_closed"] = out.get("stage") in CLOSED_STAGES
    return out


def task_opportunity_context(
    conn, opportunity_id: str | None, *, customer_id: str | None = None,
) -> dict | None:
    """Compact read-only opportunity context for existing V2 task/worker views."""
    oid = str(opportunity_id or "").strip()
    if not oid:
        return None
    sql = """SELECT id,customer_id,title,stage,product_codes_json,application
             FROM sales_opportunities WHERE id=?"""
    args: list[Any] = [oid]
    if customer_id:
        sql += " AND customer_id=?"
        args.append(customer_id)
    row = _row(conn, sql, tuple(args))
    decoded = _decode(row)
    if not decoded:
        return None
    return {
        "opportunity_id": decoded["id"],
        "title": decoded.get("title"),
        "stage": decoded.get("stage"),
        "stage_label": decoded.get("stage_label"),
        "product_codes": decoded.get("product_codes") or [],
        "application": decoded.get("application"),
        "is_closed": bool(decoded.get("is_closed")),
    }


def _customer(conn, customer_id: str) -> dict:
    row = _row(conn, "SELECT * FROM customers WHERE id=?", (customer_id,))
    if not row:
        raise OpportunityError(f"customer {customer_id} not found", 404)
    return row


def _assert_customer_open_for_new_opportunity(customer: dict) -> None:
    if int(customer.get("excluded") or 0):
        raise OpportunityError("客户已排除，不能创建新的活动商机")
    if customer.get("merged_into"):
        raise OpportunityError(f"客户已合并到 {customer['merged_into']}，请在主客户下创建商机")
    if customer.get("status") == "不再开发":
        raise OpportunityError("客户已标记不再开发，不能创建新的活动商机")


def _canonical_products(conn, product_codes: Iterable[str] | None) -> list[str]:
    values: list[str] = []
    for raw in product_codes or []:
        code = str(raw or "").strip()
        if code and code not in values:
            values.append(code)
    if not values:
        return []
    placeholders = ",".join("?" for _ in values)
    found = {r[0] for r in conn.execute(
        f"SELECT code FROM products WHERE code IN ({placeholders})", values
    ).fetchall()}
    missing = [x for x in values if x not in found]
    if missing:
        raise OpportunityError("产品必须使用 CRM 产品库中的标准牌号；未识别：" + ", ".join(missing))
    return values


def _validate_source_candidate(conn, source_candidate_id: str | None, customer_id: str) -> None:
    if not source_candidate_id:
        return
    row = _row(conn, "SELECT id,crm_customer_id FROM prospect_candidates WHERE id=?", (source_candidate_id,))
    if not row:
        raise OpportunityError(f"source candidate {source_candidate_id} not found", 404)
    linked = row.get("crm_customer_id")
    if linked and linked != customer_id:
        raise OpportunityError(f"候选 {source_candidate_id} 已关联其他 CRM 客户 {linked}")


def create_opportunity(
    conn,
    customer_id: str,
    *,
    title: str | None = None,
    source_candidate_id: str | None = None,
    stage: str = "new",
    priority: str = "normal",
    product_codes: Iterable[str] | None = None,
    application: str | None = None,
    demand_summary: str | None = None,
    commercial_context: str | None = None,
    next_action: str | None = None,
    next_action_at: str | None = None,
    blocker: str | None = None,
    owner: str | None = None,
    actor: str = "web",
) -> dict:
    customer = _customer(conn, customer_id)
    _assert_customer_open_for_new_opportunity(customer)
    if stage not in STAGES:
        raise OpportunityError(f"stage 需为：{', '.join(STAGES)}")
    if stage in CLOSED_STAGES:
        raise OpportunityError("新建商机不能直接处于成交/失单状态")
    if priority not in PRIORITIES:
        raise OpportunityError(f"priority 需为：{', '.join(PRIORITIES)}")
    _validate_source_candidate(conn, source_candidate_id, customer_id)
    products = _canonical_products(conn, product_codes)
    clean_title = (title or "").strip()
    if not clean_title:
        clean_title = " / ".join(products[:3]) or (application or "").strip() or "未命名商机"
    oid = IdGen(conn, "sales_opportunities", "OPP").next()
    now = now_str()
    conn.execute(
        """INSERT INTO sales_opportunities(
               id,customer_id,source_candidate_id,title,stage,priority,product_codes_json,
               application,demand_summary,commercial_context,next_action,next_action_at,
               blocker,owner,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            oid, customer_id, source_candidate_id, clean_title, stage, priority,
            json.dumps(products, ensure_ascii=False), application, demand_summary,
            commercial_context, next_action, next_action_at, blocker, owner, now, now,
        ),
    )
    after = _row(conn, "SELECT * FROM sales_opportunities WHERE id=?", (oid,)) or {}
    SV.log_changes(conn, "sales_opportunities", oid, {}, after,
                   reason="CRM V3 创建商机", actor=actor)
    if stage not in CLOSED_STAGES:
        CCS.close_quiet_close_tasks(
            conn, customer_id, trigger_type="opportunity", trigger_id=oid,
            trigger_at=now, actor=actor,
        )
    return _decode(after) or {}


def get_opportunity(conn, opportunity_id: str) -> dict:
    row = _row(
        conn,
        """SELECT o.*, c.name customer_name, c.status customer_status, c.country customer_country
           FROM sales_opportunities o JOIN customers c ON c.id=o.customer_id WHERE o.id=?""",
        (opportunity_id,),
    )
    if not row:
        raise OpportunityError(f"opportunity {opportunity_id} not found", 404)
    return _decode(row) or {}


def list_opportunities(conn, *, customer_id: str | None = None, stage: str | None = None,
                       active_only: bool = False, limit: int = 200) -> list[dict]:
    where: list[str] = []
    args: list[Any] = []
    if customer_id:
        where.append("o.customer_id=?")
        args.append(customer_id)
    if stage:
        if stage not in STAGES:
            raise OpportunityError(f"unknown stage {stage}")
        where.append("o.stage=?")
        args.append(stage)
    if active_only:
        where.append("o.stage NOT IN ('won','lost')")
    sql = """SELECT o.*, c.name customer_name, c.status customer_status, c.country customer_country
             FROM sales_opportunities o JOIN customers c ON c.id=o.customer_id"""
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY CASE o.priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, " \
           "(o.next_action_at IS NULL), o.next_action_at, o.updated_at DESC LIMIT ?"
    args.append(max(1, min(int(limit or 200), 500)))
    return [_decode(dict(r)) or {} for r in conn.execute(sql, args).fetchall()]


def _source_candidate_summary(conn, candidate_id: str | None) -> dict | None:
    candidate_id = str(candidate_id or "").strip()
    if not candidate_id:
        return None
    row = _row(
        conn,
        """SELECT id,discovery_run_id,company_name,country,target_country,website,domain,
                  company_type,buyer_fit,review_priority,review_tier,total_score,
                  discovery_status,crm_customer_id,created_at,updated_at
           FROM prospect_candidates WHERE id=?""",
        (candidate_id,),
    )
    return row


def _linked_open_tasks(conn, opportunity_id: str) -> list[dict]:
    return [
        dict(r) for r in conn.execute(
            """SELECT id,customer_id,opportunity_id,action,due_date,kind,priority,status,
                      is_send,task_type,auto_policy,worker_state,next_worker_at,
                      processing_state,created_at,updated_at
               FROM tasks
               WHERE opportunity_id=? AND status='open'
               ORDER BY (due_date IS NULL),due_date,
                        CASE priority WHEN 'A' THEN 0 WHEN 'B' THEN 1 WHEN 'C' THEN 2 ELSE 3 END,
                        created_at,id""",
            (opportunity_id,),
        ).fetchall()
    ]


def opportunity_card(conn, opportunity_id: str) -> dict:
    """UI-safe read model for one opportunity; no mutation or auto execution."""
    item = get_opportunity(conn, opportunity_id)
    open_tasks = _linked_open_tasks(conn, opportunity_id)
    item["source_candidate"] = _source_candidate_summary(
        conn, item.get("source_candidate_id")
    )
    item["next_best_action"] = next_best_action(conn, opportunity_id)
    item["open_tasks"] = open_tasks
    # Display the actual owner and due date, not only the nullable manual
    # next_action column. Never write a stage/owner inferred from this card.
    actual=next((t for t in open_tasks if t.get("processing_state")=="needs_human"
                  or t.get("worker_state")=="needs_human"),None)
    actual=actual or (open_tasks[0] if open_tasks else None)
    internal=conn.execute(
        """SELECT id,task_type,due_date FROM tasks
           WHERE customer_id=? AND status='open'
             AND task_type IN ('lanjing_existing_country_research',
                               'lanjing_existing_entity_check')
             AND processing_state IN ('research_due','research_retry','processing')
             AND COALESCE(attempt_index,0)<3
           ORDER BY due_date,id LIMIT 1""",(item["customer_id"],)).fetchone()
    if actual:
        item["effective_next_step"]={
            "source":"open_task","task_id":actual["id"],
            "action":actual.get("action"),"due_at":actual.get("due_date"),
            "owner":"human" if (actual.get("processing_state")=="needs_human"
                  or actual.get("worker_state")=="needs_human"
                  or actual.get("task_type") in (
                      "opportunity_explicit_action",
                      "opportunity_commercial_identity_gate")) else "crm_worker",
            "requires_customer_outbound_approval":bool(actual.get("is_send"))}
    elif internal and item["next_best_action"].get("blocked"):
        item["effective_next_step"]={
            "source":"existing_internal_research","task_id":internal["id"],
            "action":"CRM Worker核查公司主体/国家后再决定下一步",
            "due_at":internal["due_date"],"owner":"crm_worker",
            "requires_customer_outbound_approval":False}
    else:
        suggestion=item["next_best_action"]
        item["effective_next_step"]={
            "source":"recommendation","task_id":None,
            "action":suggestion.get("label"),
            "due_at":suggestion.get("due_at"),"owner":"needs_decision"
                     if suggestion.get("blocked") else "crm_worker",
            "requires_customer_outbound_approval":False}
    item["open_task_count"] = len(open_tasks)
    item["samples"] = [dict(r) for r in conn.execute(
        """SELECT * FROM opportunity_samples WHERE opportunity_id=?
           ORDER BY created_at,id""",
        (opportunity_id,),
    ).fetchall()]
    item["sample_count"] = len(item["samples"])
    return item


def customer_opportunity_cards(
    conn, customer_id: str, *, active_only: bool = False, limit: int = 100,
) -> dict:
    """Customer-detail read model for the future V3 opportunity cards UI."""
    customer = _customer(conn, customer_id)
    opportunities = list_opportunities(
        conn, customer_id=customer_id, active_only=active_only, limit=limit,
    )
    items = [opportunity_card(conn, item["id"]) for item in opportunities]
    return {
        "customer_id": customer_id,
        "customer_name": customer.get("name"),
        "items": items,
        "total": len(items),
        "active": sum(1 for item in items if not item.get("is_closed")),
        "closed": sum(1 for item in items if item.get("is_closed")),
    }


def update_opportunity(conn, opportunity_id: str, values: dict[str, Any], *, actor: str = "web",
                       reason: str | None = None) -> dict:
    before = _row(conn, "SELECT * FROM sales_opportunities WHERE id=?", (opportunity_id,))
    if not before:
        raise OpportunityError(f"opportunity {opportunity_id} not found", 404)
    allowed = {
        "title", "stage", "priority", "product_codes", "application", "demand_summary",
        "commercial_context", "next_action", "next_action_at", "blocker", "owner", "closed_reason",
        "actual_payment_terms", "payment_on_time", "payment_note",
    }
    unknown = set(values) - allowed
    if unknown:
        raise OpportunityError("不可修改字段：" + ", ".join(sorted(unknown)))
    patch = dict(values)
    if "stage" in patch and patch["stage"] not in STAGES:
        raise OpportunityError(f"stage 需为：{', '.join(STAGES)}")
    if "priority" in patch and patch["priority"] not in PRIORITIES:
        raise OpportunityError(f"priority 需为：{', '.join(PRIORITIES)}")
    if "payment_on_time" in patch and patch["payment_on_time"] is not None:
        if type(patch["payment_on_time"]) is not int or patch["payment_on_time"] not in (0, 1):
            raise OpportunityError("payment_on_time 仅允许 0（逾期/异常）、1（按时回款）或 null")
    if "product_codes" in patch:
        patch["product_codes_json"] = json.dumps(
            _canonical_products(conn, patch.pop("product_codes")), ensure_ascii=False
        )
    target_stage = patch.get("stage", before.get("stage"))
    previous_stage = before.get("stage")
    # A stage transition invalidates an old stage-specific next action unless the
    # caller explicitly supplies its replacement. This prevents an old research
    # action/date from surviving into quote/sample or trial stages.
    if target_stage != previous_stage:
        if "next_action" not in patch:
            patch["next_action"] = None
        if "next_action_at" not in patch:
            patch["next_action_at"] = None
    closed_reason = patch.get("closed_reason", before.get("closed_reason"))
    if target_stage == "lost":
        # A fresh transition into lost must carry a fresh reason. Do not allow an old
        # closed_reason from a prior lost/reopen cycle to silently satisfy this guard.
        if previous_stage != "lost" and not str(patch.get("closed_reason") or "").strip():
            raise OpportunityError("商机标记为 lost 时必须填写 closed_reason")
        if previous_stage == "lost" and not str(closed_reason or "").strip():
            raise OpportunityError("商机标记为 lost 时必须填写 closed_reason")
    if target_stage in CLOSED_STAGES:
        patch["closed_at"] = before.get("closed_at") or now_str()
    elif previous_stage in CLOSED_STAGES and target_stage not in CLOSED_STAGES:
        patch["closed_at"] = None
        patch["closed_reason"] = None
    patch["updated_at"] = now_str()
    if not patch:
        return get_opportunity(conn, opportunity_id)
    cols = list(patch)
    conn.execute(
        f"UPDATE sales_opportunities SET {', '.join(f'{k}=?' for k in cols)} WHERE id=?",
        [patch[k] for k in cols] + [opportunity_id],
    )
    after = _row(conn, "SELECT * FROM sales_opportunities WHERE id=?", (opportunity_id,)) or {}
    SV.log_changes(conn, "sales_opportunities", opportunity_id, before, after,
                   reason=reason or "CRM V3 更新商机", actor=actor)
    if str(after.get("stage") or "") not in CLOSED_STAGES:
        CCS.close_quiet_close_tasks(
            conn, str(after.get("customer_id") or before.get("customer_id") or ""),
            trigger_type="opportunity", trigger_id=opportunity_id,
            trigger_at=str(after.get("updated_at") or now_str()), actor=actor,
        )
    return get_opportunity(conn, opportunity_id)


def _open_task(
    conn, customer_id: str, *, opportunity_id: str | None = None,
    exclude_task_id: str | None = None,
) -> dict | None:
    where = ["customer_id=?", "status='open'", "kind='action'"]
    args: list[Any] = [customer_id]
    if opportunity_id:
        # Unlinked tasks remain customer-wide and conservative. A Task explicitly
        # linked to another opportunity must not block this opportunity.
        where.append("(opportunity_id IS NULL OR opportunity_id=?)")
        args.append(opportunity_id)
    if exclude_task_id:
        where.append("id<>?")
        args.append(exclude_task_id)
    return _row(
        conn,
        f"""SELECT * FROM tasks WHERE {' AND '.join(where)}
            ORDER BY (due_date IS NULL), due_date, created_at LIMIT 1""",
        tuple(args),
    )

def _recent_completed_opportunity_task_count(
    conn, opportunity_id: str, task_type: str, *, cutoff: str,
) -> int:
    row = conn.execute(
        """SELECT COUNT(*) FROM tasks
           WHERE opportunity_id=? AND task_type=? AND status='done'
             AND COALESCE(done_at,updated_at,created_at)>=?""",
        (opportunity_id, task_type, cutoff),
    ).fetchone()
    return int(row[0] or 0)



def _business_day_due(sent_at: str, days: int = 3) -> str | None:
    """Internal due date only; NOT a customer-local sending authorization."""
    try:
        at = datetime.datetime.fromisoformat(str(sent_at)[:19])
    except (ValueError, TypeError):
        return None
    count = 0
    while count < days:
        at += datetime.timedelta(days=1)
        if at.weekday() < 5:
            count += 1
    return at.replace(hour=10, minute=0, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")


def _quote_sample_action(conn, opp: dict) -> dict[str, Any]:
    """Only actionable commercial evidence can trigger a quote/sample follow-up.

    Historical stage labels alone cannot prove a quote was sent or sample shipped.
    When facts are missing, produce a non-sending internal action instead.
    """
    oid = opp["id"]
    samples = [dict(r) for r in conn.execute(
        """SELECT id,status,feedback_due_at,delivered_at,shipped_at
           FROM opportunity_samples WHERE opportunity_id=? AND status<>'cancelled'
           ORDER BY updated_at DESC,id DESC""", (oid,)
    ).fetchall()]
    unfinished = [r for r in samples if r["status"] not in {"completed"}]
    if unfinished:
        # A delivered sample cannot unlock a test-feedback contact while another
        # sample in the same opportunity is still awaiting details/shipment/signoff.
        pending = [r for r in unfinished if r["status"] not in {"delivered", "feedback_due"}]
        item = pending[0] if pending else min(
            unfinished, key=lambda r: str(r.get("feedback_due_at") or "9999")
        )
        status = str(item["status"] or "")
        key = "sample:" + str(item["id"]) + ":" + status
        if status in {"delivered", "feedback_due"} and item.get("delivered_at"):
            return {"action": "collect_trial_feedback", "label": "收集已送达样品的测试反馈",
                    "reason": "有真实送达证据；尚未记录测试反馈", "evidence_key": key,
                    "due_at": item.get("feedback_due_at")}
        labels = {
            "awaiting_details": "核对样品规格、数量和收件资料",
            "awaiting_shipment_confirmation": "核实样品安排与实际寄出证据",
            "shipped": "核实样品物流签收结果",
        }
        return {"action": "explicit_next_action",
                "label": labels.get(status, "人工核对样品真实状态"),
                "reason": "样品仍在物流或准备阶段；不得假定已经寄出或送达",
                "evidence_key": key}
    # The authoritative source is a real sent outbox, not a loose quote row.
    import database_access as DB_ACCESS
    today_bj = DB_ACCESS.sql_for(
        conn,
        sqlite="date('now','localtime')",
        pg="to_char(now() AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD')",
    )
    confirmed = conn.execute(
        f"""SELECT q.event_id,MAX(e.sent_at) sent_at,
                  SUM(CASE WHEN TRIM(COALESCE(q.valid_until,''))='' THEN 1 ELSE 0 END) missing_validity,
                   SUM(CASE WHEN TRIM(COALESCE(q.valid_until,''))<>''
                             AND SUBSTR(q.valid_until,1,10)<{today_bj}
                            THEN 1 ELSE 0 END) expired_validity
           FROM quotes q JOIN email_outbox e
             ON e.crm_event_id=q.event_id AND e.customer_id=q.customer_id
            AND e.status IN ('sent','sent_archive_failed') AND e.sent_at IS NOT NULL
            AND COALESCE(e.smtp_status,'sent')='sent'
            AND COALESCE(e.delivery_status,'smtp_accepted_all')='smtp_accepted_all'
            AND e.last_bounce_at IS NULL
            AND NOT EXISTS (SELECT 1 FROM email_bounces b WHERE b.outbox_id=e.id)
           WHERE q.opportunity_id=? AND COALESCE(q.event_id,'')<>''
           GROUP BY q.event_id ORDER BY sent_at DESC,q.event_id DESC LIMIT 1""",
        (oid,),
    ).fetchone()
    if confirmed:
        sent_at = str(confirmed["sent_at"])
        due = _business_day_due(sent_at)
        newer_reply = conn.execute(
            """SELECT id FROM events WHERE customer_id=?
                 AND direction IN ('in','inbound') AND event_type='客户回复'
                 AND occurred_at_bj>=? ORDER BY occurred_at_bj DESC,id DESC LIMIT 1""",
            (opp["customer_id"], sent_at),
        ).fetchone()
        if newer_reply:
            return {"action": "explicit_next_action", "label": "先处理报价后的最新客户回复",
                    "reason": "客户已经回复报价；禁止再自动生成无回复催单",
                    "evidence_key": "quote_reply:" + str(newer_reply["id"])}
        # Missing or expired *price validity* is not an obstacle to asking a
        # buyer whether they have feedback on a genuinely sent quote.
        # It DOES forbid promising that an old price is still valid. Terms
        # verification belongs at order/renegotiation time, or when asked.
        terms = ("expired" if confirmed["expired_validity"] else
                 "unspecified" if confirmed["missing_validity"] else "recorded")
        return {"action": "follow_quote_sample", "label": "跟进已真实发送报价的客户反馈",
                "reason": ("已确认报价真实发送；询问客户对报价的看法和采购计划，"
                           "不能擅自承诺旧价格仍有效或编造报价有效期；"
                           "有效期仅作内部资料提醒，订单或客户明确询问时再核实"),
                "due_at": due, "evidence_key": "quote:" + str(confirmed["event_id"]),
                "quote_terms_status": terms}
    # A previously attempted quotation with refusal/bounce must NOT be
    # recast as an unquoted RFQ and sent again to a failed recipient.
    failed_quote=conn.execute(
        """SELECT e.id FROM quotes q JOIN email_outbox e
            ON e.crm_event_id=q.event_id AND e.customer_id=q.customer_id
           WHERE q.opportunity_id=? AND e.sent_at IS NOT NULL
             AND (e.delivery_status IN ('partial_smtp_refusal','failed')
                  OR e.last_bounce_at IS NOT NULL
                  OR EXISTS (SELECT 1 FROM email_bounces b WHERE b.outbox_id=e.id))
           LIMIT 1""",(oid,),
    ).fetchone()
    if failed_quote:
        return {"action":"explicit_next_action","label":"核实原报价退信，选择可用收件渠道",
                "reason":"曾向客户发送报价但已出现明确退信或拒收；禁止当作未报价而重复发送",
                "evidence_key":"quote_delivery_failure:"+str(failed_quote["id"])}
    # A linked inbound commercial request may legitimately need its FIRST quote/sample response.
    inbound = conn.execute(
        """SELECT e.id FROM events e
           WHERE e.customer_id=?
             AND e.direction IN ('in','inbound')
             AND e.event_type='客户回复'
           ORDER BY e.occurred_at_bj DESC,e.id DESC LIMIT 1""",
        (opp["customer_id"],),
    ).fetchone()
    if inbound:
        return {"action": "prepare_quote_sample", "label": "根据客户真实回复准备报价/样品/资料",
                "reason": "已有客户回复证据，但尚无已确认外发的报价或已落实的样品",
                "evidence_key": "reply:" + str(inbound["id"])}
    return {"action": "explicit_next_action", "label": "核实报价或索样证据并确定下一步",
            "reason": "商机阶段为报价/样品，但未找到可信的报价发送或样品操作证据；禁止凭阶段名称发信",
            "evidence_key": "commercial_evidence_missing"}


def _accepted_quote_feedback_action(conn, opp: dict) -> dict[str, Any] | None:
    """SMTP-accepted, unbounced actual quote can trigger *review-only* feedback.

    No recipient open/read receipt is required. This is NOT a declaration of
    final inbox delivery, buyer identity, destination or trade compliance.
    """
    if opp.get("stage") != "quote_sample":
        return None
    action = _quote_sample_action(conn, opp)
    if action.get("action") != "follow_quote_sample":
        return None
    event_id = str(action.get("evidence_key") or "").removeprefix("quote:")
    valid = conn.execute(
        """SELECT 1 FROM email_outbox e
           WHERE e.customer_id=? AND e.crm_event_id=?
             AND e.status IN ('sent','sent_archive_failed')
             AND e.sent_at IS NOT NULL
             AND COALESCE(e.smtp_status,'sent')='sent'
             AND COALESCE(e.delivery_status,'smtp_accepted_all')='smtp_accepted_all'
             AND e.last_bounce_at IS NULL
             AND NOT EXISTS (
               SELECT 1 FROM email_bounces b WHERE b.outbox_id=e.id)
           LIMIT 1""",
        (opp["customer_id"], event_id),
    ).fetchone()
    return action if valid else None


_OUTDATED_AUTOMATIC_QUOTE_ACTIONS = frozenset({
    "补齐已发报价有效期，再确定客户跟进",
    "复核过期报价与当前价格，再确定客户跟进",
})


def system_generated_stale_quote_terms_action(conn, opp: dict) -> bool:
    """Only bypass the superseded *machine-authored* validity blocker.

    Human-authored commercial next actions and deadlines always win.
    Checking field-level provenance avoids silently rewriting user choices.
    """
    if (opp.get("stage")!="quote_sample" or
            str(opp.get("next_action") or "").strip() not in
            _OUTDATED_AUTOMATIC_QUOTE_ACTIONS):
        return False
    entry=conn.execute(
        """SELECT actor,new_value,reason FROM change_log
             WHERE entity='sales_opportunities' AND entity_id=?
               AND field='next_action'
             ORDER BY id DESC LIMIT 1""",(opp["id"],)
    ).fetchone()
    return bool(
        entry and entry["actor"]=="opportunity_task_worker"
        and entry["new_value"]==opp["next_action"]
        and "仅补缺失的商机内部下一动作日期" in (entry["reason"] or "")
    )


def system_generated_quote_feedback_action(conn, opp: dict) -> bool:
    """A machine-authored display label is NOT a human-chosen override."""
    if (opp.get("stage")!="quote_sample" or
            str(opp.get("next_action") or "").strip()!="跟进已真实发送报价的客户反馈"):
        return False
    entry=conn.execute(
        """SELECT actor,new_value,reason FROM change_log
           WHERE entity='sales_opportunities' AND entity_id=?
             AND field='next_action' ORDER BY id DESC LIMIT 1""",
        (opp["id"],)
    ).fetchone()
    return bool(
        entry
        and entry["actor"] in {"opportunity_task_worker", "opportunity_due_reconciler"}
        and entry["new_value"] == opp["next_action"]
        and (
            "自动生成的有效期缺失阻塞已失效" in str(entry["reason"] or "")
            or "仅补缺失的商机内部下一动作日期" in str(entry["reason"] or "")
        )
    )


def next_best_action(
    conn, opportunity_id: str, *, exclude_task_id: str | None = None,
) -> dict:
    opp = get_opportunity(conn, opportunity_id)
    customer = _customer(conn, opp["customer_id"])
    base = {
        "opportunity_id": opportunity_id,
        "customer_id": opp["customer_id"],
        "stage": opp["stage"],
        "stage_label": opp["stage_label"],
        "action": None,
        "label": "无需动作",
        "reason": "",
        "due_at": opp.get("next_action_at"),
        "blocked": False,
        "blockers": [],
        "auto_execute": False,
    }
    if opp["stage"] in CLOSED_STAGES:
        base["reason"] = "商机已关闭"
        return base

    blockers: list[str] = []
    if int(customer.get("excluded") or 0):
        blockers.append("客户已排除")
    if customer.get("merged_into"):
        blockers.append(f"客户已合并到 {customer['merged_into']}")
    if customer.get("status") == "不再开发":
        blockers.append("客户已标记不再开发")
    p1 = _row(
        conn,
        """SELECT id,action FROM tasks WHERE customer_id=? AND status='open'
           AND action LIKE '【系统高风险异常待处理】%' ORDER BY created_at LIMIT 1""",
        (opp["customer_id"],),
    )
    if p1:
        blockers.append(f"存在高风险异常待办 {p1['id']}")
    if blockers:
        base.update(action="resolve_blocker", label="先解除阻塞", reason="；".join(blockers),
                    blocked=True, blockers=blockers)
        return base

    accepted_quote_feedback = _accepted_quote_feedback_action(conn, opp)
    # A genuine inbound RFQ can be quoted and followed up without first
    # proving the buyer's legal entity, domain ownership or final destination.
    # Preliminary research is useful context, NOT a required human gate.
    # Pricing commitments, shipment and trade-compliance checks remain in
    # their own transaction stages; recipient/email safety stays mandatory.
    profile=str(customer.get("profile_md") or "")

    if str(opp.get("blocker") or "").strip():
        base.update(action="resolve_blocker", label="处理商机阻塞",
                    reason=str(opp["blocker"]), blocked=True, blockers=[str(opp["blocker"])])
        return base

    next_action_text = str(opp.get("next_action") or "").strip()
    identity_provenance = conn.execute(
        """SELECT actor FROM change_log
           WHERE entity='sales_opportunities' AND entity_id=?
             AND field='next_action' ORDER BY id DESC LIMIT 1""",
        (opportunity_id,),
    ).fetchone() if str(customer.get("source_primary") or "")=="Email Inquiry" else None
    auto_identity_reminder = bool(
        opp["stage"]=="quote_sample"
        and next_action_text.startswith("内部核实报价/样品状态与下一步：核实新询盘企业主体")
        and identity_provenance
        and identity_provenance["actor"]=="opportunity_task_worker"
    )
    if (next_action_text and not auto_identity_reminder
            and not system_generated_stale_quote_terms_action(conn,opp)
            and not system_generated_quote_feedback_action(conn,opp)):
        base.update(action="explicit_next_action", label=str(opp["next_action"]),
                    reason="使用商机中已明确记录的下一动作")
        return base

    profile_ready = bool(str(customer.get("profile_md") or "").strip())
    usable_contact = conn.execute(
        """SELECT 1 FROM contacts WHERE customer_id=? AND COALESCE(is_do_not_send,0)=0
           AND (COALESCE(email,'')<>'' OR COALESCE(whatsapp,'')<>'' OR COALESCE(phone,'')<>'') LIMIT 1""",
        (opp["customer_id"],),
    ).fetchone()
    retry_cutoff = (
        datetime.datetime.now() - datetime.timedelta(days=RESEARCH_RETRY_WINDOW_DAYS)
    ).strftime("%Y-%m-%d %H:%M:%S")
    if not profile_ready and opp["stage"] not in {"qualified", "quote_sample", "trial", "negotiating"}:
        attempts = _recent_completed_opportunity_task_count(
            conn, opportunity_id, "opportunity_research_company", cutoff=retry_cutoff,
        )
        if attempts >= COMPANY_RESEARCH_RETRY_LIMIT:
            reason = (
                f"近 {RESEARCH_RETRY_WINDOW_DAYS} 天已完成 {attempts} 次公司/应用背调任务，"
                "但仍未形成可复用公司画像；停止自动重复背调，需要人工补充可验证证据或调整商机阶段。"
            )
            base.update(
                action="resolve_blocker",
                label="停止重复背调，人工复核证据缺口",
                reason=reason,
                blocked=True,
                blockers=[reason],
                auto_execute=False,
                retry_count=attempts,
                retry_limit=COMPANY_RESEARCH_RETRY_LIMIT,
            )
            return base
    if not profile_ready and opp["stage"] not in {"qualified", "quote_sample", "trial", "negotiating"}:
        base.update(action="research_company", label="补齐公司与应用背调",
                    reason="商机推进前缺少可复用的客户背调资料")
        return base
    if not usable_contact and opp["stage"] not in {"qualified", "quote_sample", "trial", "negotiating"}:
        attempts = _recent_completed_opportunity_task_count(
            conn, opportunity_id, "contact_research", cutoff=retry_cutoff,
        )
        if attempts >= CONTACT_RESEARCH_RETRY_LIMIT:
            reason = (
                f"近 {RESEARCH_RETRY_WINDOW_DAYS} 天已完成 {attempts} 次联系人研究，"
                "仍没有可用且未禁发的联系人；停止自动重复研究，需要人工核验官方联系人或调整触达路径。"
            )
            base.update(
                action="resolve_blocker",
                label="停止重复联系人研究，人工复核",
                reason=reason,
                blocked=True,
                blockers=[reason],
                auto_execute=False,
                retry_count=attempts,
                retry_limit=CONTACT_RESEARCH_RETRY_LIMIT,
            )
            return base
        base.update(action="research_contact", label="补齐可用联系人",
                    reason="没有可用于邮件、WhatsApp 或电话的非禁发联系人")
        return base

    pending = _row(
        conn,
        """SELECT 'email' channel,status,id FROM email_outbox WHERE customer_id=?
           AND status IN ('draft','awaiting_approval','approved','scheduled','sending')
           AND (task_id IS NULL OR task_id IN (
             SELECT id FROM tasks WHERE opportunity_id IS NULL OR opportunity_id=?
           ))
           ORDER BY created_at DESC LIMIT 1""",
        (opp["customer_id"], opportunity_id),
    )
    if not pending:
        pending = _row(
            conn,
            """SELECT 'whatsapp' channel,status,id FROM whatsapp_outbox WHERE customer_id=?
               AND status IN ('draft','awaiting_approval','approved','scheduled','sending','awaiting_confirmation')
               AND (task_id IS NULL OR task_id IN (
                 SELECT id FROM tasks WHERE opportunity_id IS NULL OR opportunity_id=?
               ))
               ORDER BY created_at DESC LIMIT 1""",
            (opp["customer_id"], opportunity_id),
        )
    if pending:
        if pending["status"] in {"draft", "awaiting_approval"}:
            base.update(action="review_outbound", label="审核待发内容",
                        reason=f"{pending['channel']} {pending['id']} 正等待人工审批")
        elif pending["status"] == "approved":
            base.update(action="dispatch_decision", label="确认立即发送或定时发送",
                        reason=f"{pending['channel']} {pending['id']} 已批准但尚未派发")
        else:
            base.update(action="wait_delivery", label="等待已排程/发送任务回执",
                        reason=f"{pending['channel']} {pending['id']} 当前状态 {pending['status']}")
        return base

    if opp["stage"] == "quote_sample" and customer.get("source_primary")=="Email Inquiry":
        # Research and legacy legal-identity tasks do not own ordinary inquiry
        # quotation or feedback. Ignore them here without treating an
        # unverified legal entity as verified.
        task = _row(conn,
            """SELECT * FROM tasks WHERE customer_id=? AND status='open'
               AND kind='action' AND (opportunity_id IS NULL OR opportunity_id=?)
               AND task_type NOT IN (
                 'opportunity_commercial_identity_gate',
                 'lanjing_existing_country_research',
                 'lanjing_existing_entity_check',
                 'opportunity_research_dependency')
               AND (CAST(? AS TEXT) IS NULL OR id<>?)
               ORDER BY (due_date IS NULL),due_date,created_at LIMIT 1""",
            (opp["customer_id"],opportunity_id,exclude_task_id,exclude_task_id))
    else:
        task = _open_task(
            conn, opp["customer_id"], opportunity_id=opportunity_id,
            exclude_task_id=exclude_task_id,
        )
    if task and task.get("due_date"):
        base.update(action="execute_open_task", label=task.get("action") or "执行到期待办",
                    reason=f"沿用 CRM 已存在的开放待办 {task['id']}", due_at=task.get("due_date"))
        return base

    if accepted_quote_feedback is not None:
        base.update(accepted_quote_feedback)
        base["reason"] += "；企业主体及目的地核验继续独立进行，普通反馈草稿不表示交易获批"
        return base

    stage_actions = {
        "new": ("qualify_opportunity", "确认商机目标", "明确产品、应用和当前业务目标后再外联"),
        "researching": ("qualify_opportunity", "完成商机资格确认", "背调阶段应收敛到具体产品/应用/联系人"),
        "ready_to_contact": ("prepare_outreach", "准备首轮触达", "商机已经具备背调与联系人基础"),
        "contacted": ("wait_reply", "等待回复或到期再跟进", "已触达且当前没有更早到期的 CRM 待办"),
        "engaged": ("clarify_need", "澄清真实需求", "客户已有互动，下一步应确认牌号、应用、规格、时间或采购窗口"),
        "qualified": ("prepare_quote_sample", "准备报价/样品/技术资料", "需求已确认，应推进可验证的商业动作"),
        "quote_sample": ("follow_quote_sample", "跟进报价/样品结果", "等待客户对报价、资料或样品给出结果"),
        "trial": ("collect_trial_feedback", "收集测试反馈", "商机处于客户测试阶段"),
        "negotiating": ("resolve_terms", "推进商务条件", "商机已进入价格、数量、条款或交付条件确认"),
        "nurture": ("review_nurture", "复核培育条件", "长期培育商机只在有新价值或明确时间点时重新触达"),
    }
    if opp["stage"] == "quote_sample":
        base.update(_quote_sample_action(conn, opp))
        return base
    if opp["stage"] == "trial":
        # Stage labels alone do not prove delivery or an actual customer trial.
        # Human-authored explicit next actions are handled earlier in the function.
        delivered = conn.execute(
            """SELECT id,feedback_due_at FROM opportunity_samples
               WHERE opportunity_id=? AND status IN ('delivered','feedback_due')
                 AND delivered_at IS NOT NULL
               ORDER BY COALESCE(feedback_due_at,delivered_at),id LIMIT 1""",
            (opportunity_id,),
        ).fetchone()
        if not delivered:
            base.update(action="explicit_next_action",
                        label="核实测试开始或样品送达的真实证据",
                        reason="测试中状态没有已送达样品证据；先内部核实，不能假定客户已经测试",
                        evidence_key="trial_evidence_missing")
            return base
        base.update(action="collect_trial_feedback",label="收集已送达样品的测试反馈",
                    reason="有样品送达证据，按测试反馈日期推进",
                    due_at=delivered["feedback_due_at"],
                    evidence_key="trial_sample:" + str(delivered["id"]))
        return base
    action, label, reason = stage_actions.get(opp["stage"], ("review_opportunity", "复核商机", "需要人工判断下一步"))
    base.update(action=action, label=label, reason=reason)
    return base


def summary(conn) -> dict:
    rows = [dict(r) for r in conn.execute(
        "SELECT stage,priority,COUNT(*) n FROM sales_opportunities GROUP BY stage,priority"
    ).fetchall()]
    by_stage = {s: 0 for s in STAGES}
    active = closed = 0
    for row in rows:
        by_stage[row["stage"]] = by_stage.get(row["stage"], 0) + int(row["n"])
        if row["stage"] in CLOSED_STAGES:
            closed += int(row["n"])
        else:
            active += int(row["n"])
    return {"active": active, "closed": closed, "by_stage": by_stage, "rows": rows}
