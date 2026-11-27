"""Read-only retained-account growth evidence and next internal review candidates.

Does NOT discover new companies, infer purchases from quotes, suggest sending, or
identify generic same-category goods as verified customer requirements.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from typing import Any

VERSION = "existing-customer-growth-v1"
ROLE_ORDER = ("procurement", "technical", "quality", "logistics")
ROLE_LABELS = {
    "procurement": "采购", "technical": "技术/研发",
    "quality": "质量", "logistics": "进口/物流",
}
BAD_CONTACT = {"退信", "无MX", "语法非法", "封禁"}
ROLE_WORDS = {
    "procurement": re.compile(r"procure|purchas|sourcing|buyer|supply.chain|采购|供应链|买手", re.I),
    "technical": re.compile(r"research|technical|engineer|r\s*&\s*d|\brd\b|研发|技术|工程", re.I),
    "quality": re.compile(r"quality|\bqa\b|\bqc\b|品控|质量|质检", re.I),
    "logistics": re.compile(r"logistics|import|shipping|freight|customs|物流|进口|货运|报关", re.I),
}
DONE_SAMPLES = {"completed", "cancelled"}


def _items(s: Any) -> list[str]:
    if isinstance(s, list):
        return [str(x).strip() for x in s if str(x).strip()]
    if not s:
        return []
    try:
        v = json.loads(str(s))
    except (TypeError, ValueError):
        return []
    return [str(x).strip() for x in v if str(x).strip()] if isinstance(v, list) else []


def _matched(text: str, code: str) -> bool:
    return bool(re.search(r"(?<![A-Za-z0-9])" + re.escape(code) + r"(?![A-Za-z0-9])",
                          text, re.I))


def _catalog(conn) -> dict[str, dict]:
    return {str(r["code"]).upper(): dict(r) for r in conn.execute(
        "SELECT code,name,category,applications FROM products"
    )}


def _footprint(conn, customer_id: str, catalog: dict[str, dict]) -> list[dict]:
    evidence: dict[str, list[dict]] = defaultdict(list)

    def add(code: str, kind: str, source_id: str, strength: int, note: str):
        code = str(code or "").strip().upper()
        if code not in catalog or not source_id:
            return
        if not any(x["source_id"] == source_id and x["kind"] == kind for x in evidence[code]):
            evidence[code].append({"kind": kind, "source_id": source_id,
                                   "strength": strength, "description": note})

    # A quote row proves a quote was RECORDED, not that it was sent or accepted.
    for row in conn.execute(
        """SELECT q.id,q.product_code,q.event_id,q.opportunity_id,
                  EXISTS(SELECT 1 FROM email_outbox m
                    WHERE m.crm_event_id=q.event_id AND m.customer_id=q.customer_id
                      AND m.status IN ('sent','sent_archive_failed')
                      AND m.sent_at IS NOT NULL) confirmed_sent
           FROM quotes q WHERE q.customer_id=? ORDER BY q.created_at DESC,q.id""",
        (customer_id,),
    ):
        add(row["product_code"], "quote_sent" if row["confirmed_sent"] else "quote_recorded",
            row["id"], 4 if row["confirmed_sent"] else 3,
            "已核对真实报价邮件发送记录" if row["confirmed_sent"] else "仅登记报价，不能证明已发出")

    for row in conn.execute(
        """SELECT id,product_code,status,shipped_at,delivered_at
           FROM opportunity_samples WHERE customer_id=? ORDER BY updated_at DESC,id""",
        (customer_id,),
    ):
        status = str(row["status"] or "")
        if status in DONE_SAMPLES and status == "cancelled":
            continue
        if row["delivered_at"] and status in {"delivered", "feedback_due", "completed"}:
            kind, strength, description = "sample_delivered", 5, "有样品送达时间证据；不代表测试通过"
        elif row["shipped_at"] and status in {"shipped", "delivered", "feedback_due", "completed"}:
            kind, strength, description = "sample_shipped", 4, "有样品寄出时间，尚未确认送达"
        else:
            kind, strength, description = "sample_requested", 2, "有样品跟踪记录；未证实发货"
        add(row["product_code"], kind, row["id"], strength, description)

    for row in conn.execute(
        """SELECT id,stage,product_codes_json FROM sales_opportunities
           WHERE customer_id=? AND stage NOT IN ('lost')""", (customer_id,),
    ):
        for code in _items(row["product_codes_json"]):
            add(code, "opportunity_scope", row["id"], 1,
                "商机登记的产品范围；不代表客户已购买或实际提出需求")

    for row in conn.execute(
        """SELECT id,direction,subject,body,related_products FROM events
           WHERE customer_id=? AND direction IN ('in','inbound')""", (customer_id,),
    ):
        original = str(row["subject"] or "") + "\n" + str(row["body"] or "")
        for code in _items(row["related_products"]):
            if _matched(original, code):
                add(code, "customer_mentioned", row["id"], 3,
                    "客户来信正文明确提及；不代表确定采购")

    # AI analysis only supports mention with independently present literal text.
    for row in conn.execute(
        """SELECT a.id,a.requested_products_json,a.status,a.confidence,
                  e.subject,e.body,e.id event_id
           FROM email_reply_analysis a JOIN events e ON e.id=a.event_id
           WHERE a.customer_id=? AND e.direction IN ('in','inbound')
           AND a.status='analyzed'""", (customer_id,),
    ):
        if float(row["confidence"] or 0) < 0.75:
            continue
        original = str(row["subject"] or "") + "\n" + str(row["body"] or "")
        for code in _items(row["requested_products_json"]):
            if _matched(original, code):
                add(code, "customer_requested", row["event_id"], 4,
                    "AI 识别且客户原文含精确牌号，仍需商业核实")
    return [
        {"code": meta["code"], "name": meta.get("name") or meta["code"],
         "category": meta.get("category") or "未分类",
         "strongest_kind": sorted(items, key=lambda x: -x["strength"])[0]["kind"],
         "confidence_level": max(x["strength"] for x in items),
         "evidence": sorted(items, key=lambda x: -x["strength"])}
        for code, items in sorted(evidence.items())
        for meta in [catalog[code]]
    ]


def _contacts(conn, customer_id: str) -> dict:
    seen = {r: [] for r in ROLE_ORDER}
    role_unknown = 0
    contact_count = 0
    usable_count = 0
    for row in conn.execute(
        """SELECT id,role,role_class,email,phone,whatsapp,is_do_not_send,verify_result
           FROM contacts WHERE customer_id=?""", (customer_id,),
    ):
        contact_count += 1
        # A known role is still counted as represented, even if no usable route
        # exists. Only non-suppressed, non-bounced contacts are actionable.
        label = str(row["role_class"] or "") + " " + str(row["role"] or "")
        roles = [role for role, regex in ROLE_WORDS.items() if regex.search(label)]
        usable = (not row["is_do_not_send"]
                  and str(row["verify_result"] or "") not in BAD_CONTACT
                  and bool(row["email"] or row["phone"] or row["whatsapp"]))
        usable_count += int(usable)
        if not roles:
            role_unknown += 1
        for role in roles:
            seen[role].append({"contact_id": row["id"], "usable": bool(usable)})
    return {
        "total": contact_count, "role_unknown": role_unknown,
        "route_eligible": usable_count,
        "roles": [{"role": role, "label": ROLE_LABELS[role],
                   "known_contacts": len(seen[role]),
                   "usable_contacts": sum(int(c["usable"]) for c in seen[role]),
                   "represented": bool(seen[role])} for role in ROLE_ORDER],
        "missing_roles": [role for role in ROLE_ORDER if not seen[role]],
        "caution": "缺角色不能自动推断人员身份；禁联/退信联系人绝不作为新触达建议",
    }


def _adjacent(catalog: dict, footprint: list[dict]) -> list[dict]:
    """Only documented blend-component relations, not broad category similarity."""
    covered = {x["code"] for x in footprint}
    adjacent = {}
    for code in covered:
        p = catalog[code]
        applications = str(p.get("applications") or "")
        # The catalogue's explicit recipe provides context, NOT customer fit.
        if "配比" not in applications:
            continue
        for other in catalog:
            if other != code and other not in covered and _matched(applications, other):
                adjacent[other] = {
                    "code": other, "name": catalog[other].get("name") or other,
                    "source_product": code, "basis": "catalog_blend_component",
                    "catalog_evidence": "产品目录复配说明明确包含该牌号",
                    "recommendation_status": "technical_validation_required",
                    "customer_demand_confirmed": False,
                    "can_prepare_outreach": False,
                }
    return sorted(adjacent.values(), key=lambda x: x["code"])[:5]


def project_customer(conn, customer_id: str) -> dict:
    row = conn.execute(
        "SELECT id,name,excluded,merged_into,lifecycle_state,status FROM customers WHERE id=?",
        (customer_id,),
    ).fetchone()
    if not row:
        return {"error": "customer_not_found", "customer_id": customer_id}
    customer = dict(row)
    restricted = (bool(customer.get("excluded") or customer.get("merged_into"))
                  or customer.get("lifecycle_state") in {"do_not_contact", "paused"}
                  or customer.get("status") in {"不再开发", "暂停"})
    catalog = _catalog(conn)
    footprint = _footprint(conn, customer_id, catalog)
    contacts = _contacts(conn, customer_id)
    candidates = [] if restricted else _adjacent(catalog, footprint)
    # A live commercial opportunity always outranks speculative account growth.
    active = [dict(r) for r in conn.execute(
        """SELECT id,stage FROM sales_opportunities WHERE customer_id=?
           AND stage NOT IN ('won','lost') ORDER BY updated_at DESC,id DESC""",
        (customer_id,),
    )]
    deferred_reason = ("active_commercial_opportunity" if active else
                       "customer_restricted" if restricted else None)
    # These are internal research/qualification ideas, NOT messages or executable sends.
    actions = []
    if not deferred_reason and footprint and candidates:
        actions.append({"code": "validate_documented_product_relationship",
                        "label": "技术核对复配关联产品能否满足该客户的实际应用",
                        "evidence_product": candidates[0]["source_product"],
                        "requires_human": True, "is_send": False})
    if not deferred_reason and footprint and contacts["role_unknown"]:
        actions.append({"code": "classify_existing_contact_roles",
                        "label": "核实已有联系人在采购、技术和质量决策链中的角色",
                        "requires_human": True, "is_send": False})
    return {
        "version": VERSION, "read_only": True, "customer_id": customer_id,
        "restricted": bool(restricted), "product_footprint": footprint,
        "known_product_count": len(footprint),
        "contact_coverage": contacts, "cross_sell_review_candidates": candidates,
        "internal_action_candidates": actions[:2],
        "growth_actions_deferred_reason": deferred_reason,
        "active_opportunity_ids": [x["id"] for x in active],
        "purchase_history_known": False, "revenue_known": False,
        "no_send": True,
        "limitations": [
            "报价、需求提及和样品不能等同于采购订单或复购",
            "复配目录关系只用于内部技术评估，不证明该客户适用或需要",
            "不自动搜索联系人、建立草稿、审批或发送",
        ],
    }


def summary(conn, *, limit: int = 100) -> dict:
    # Materialized workbench candidate list is read-only, excludes suppressed,
    # and includes ONLY accounts with structured commercial evidence.
    limit = max(1, min(int(limit), 200))
    accounts = conn.execute(
        """SELECT DISTINCT c.id FROM customers c
           WHERE c.excluded=0 AND COALESCE(c.merged_into,'')=''
             AND c.lifecycle_state NOT IN ('do_not_contact','paused')
             AND (EXISTS(SELECT 1 FROM quotes q WHERE q.customer_id=c.id)
               OR EXISTS(SELECT 1 FROM opportunity_samples s WHERE s.customer_id=c.id)
               OR EXISTS(SELECT 1 FROM sales_opportunities o WHERE o.customer_id=c.id))
           ORDER BY c.id LIMIT 200""",
    ).fetchall()
    rows = []
    for customer in accounts:
        p = project_customer(conn, customer["id"])
        if p.get("restricted"):
            continue
        rows.append({"customer_id": p["customer_id"],
                     "product_count": p["known_product_count"],
                     "contact_role_gaps": len(p["contact_coverage"]["missing_roles"]),
                     "technical_review_count": len(p["cross_sell_review_candidates"]),
                     "review_count": len(p["internal_action_candidates"]),
                     "deferred_reason": p["growth_actions_deferred_reason"],
                     "next_internal_action": (p["internal_action_candidates"][0]["label"]
                                              if p["internal_action_candidates"] else None)})
    rows.sort(key=lambda x: (-x["technical_review_count"], -x["product_count"], x["customer_id"]))
    return {"version": VERSION, "read_only": True, "never_sends": True,
            "accounts_with_commercial_evidence": len(rows),
            "accounts_with_review_candidates": sum(bool(x["review_count"]) for x in rows),
            "items": rows[:limit], "limit": limit,
            "scope": "existing_crm_accounts_only"}

def _eligible_internal_reviews(conn, *, limit: int = 30) -> list[dict]:
    """No outbound side effects: only evidence-backed, currently unowned work."""
    accounts = conn.execute(
        """SELECT DISTINCT c.id,c.status FROM customers c
           JOIN quotes q ON q.customer_id=c.id
           WHERE c.excluded=0 AND COALESCE(c.merged_into,'')=''
             AND c.lifecycle_state NOT IN ('do_not_contact','paused')
             AND c.status NOT IN ('不再开发','暂停','待开发','待人工审核')
             AND NOT EXISTS(
               SELECT 1 FROM sales_opportunities o WHERE o.customer_id=c.id
                 AND o.stage NOT IN ('won','lost')
             )
             AND NOT EXISTS(
               SELECT 1 FROM tasks t WHERE t.customer_id=c.id AND t.status='open'
             )
           ORDER BY c.id LIMIT ?""",
        (max(1, min(int(limit) * 10, 100)),),
    ).fetchall()
    result = []
    for row in accounts:
        projected = project_customer(conn, row["id"])
        for action in projected.get("internal_action_candidates") or []:
            # Only technical evidence-backed assessments can automatically
            # generate an internal task; role gaps stay read-only observations.
            if action["code"] != "validate_documented_product_relationship":
                continue
            source = str(action.get("evidence_product") or "")
            candidate = next(
                (x for x in projected["cross_sell_review_candidates"]
                 if x["source_product"] == source), None
            )
            if not candidate:
                continue
            key = "retained-growth:documented-recipe:" + source + ":" + candidate["code"]
            if conn.execute(
                "SELECT 1 FROM tasks WHERE customer_id=? AND note LIKE ? LIMIT 1",
                (row["id"], "%" + key + "%"),
            ).fetchone():
                continue
            result.append({
                "customer_id": row["id"], "action_code": action["code"],
                "source_product": source, "candidate_product": candidate["code"],
                "evidence_key": key, "is_send": False, "requires_human": True,
            })
            break
        if len(result) >= limit:
            break
    return result


def preview_internal_tasks(conn, *, limit: int = 2) -> dict:
    return {"version": VERSION, "mode": "preview", "read_only": True,
            "items": _eligible_internal_reviews(conn, limit=limit),
            "never_prepares_or_sends_messages": True}


def reconcile_internal_tasks(conn, *, limit: int = 2, actor: str = "existing_customer_growth_worker") -> dict:
    """Bounded, idempotent INTERNAL task creation under CRM background owner.

    Caller owns the transaction; no send/AI/provider is invoked. Never run from
    an engineer console on production as a substitute for autonomous CRM work.
    """
    from db import IdGen, now_str
    from importers import common as C
    import services as SV

    limit = max(0, min(int(limit), 2))
    created = []
    for item in _eligible_internal_reviews(conn, limit=max(1, limit)):
        if len(created) >= limit:
            break
        cid = item["customer_id"]
        # Recheck the guard immediately before insert in this transaction.
        if conn.execute(
            "SELECT 1 FROM tasks WHERE customer_id=? AND status='open' LIMIT 1",
            (cid,),
        ).fetchone():
            continue
        if conn.execute(
            "SELECT 1 FROM tasks WHERE customer_id=? AND note LIKE ? LIMIT 1",
            (cid, "%" + item["evidence_key"] + "%"),
        ).fetchone():
            continue
        now = now_str()
        tid = C.add_structured_task(
            conn, IdGen(conn, "tasks", "TSK"), cid,
            action=("内部技术核对：" + item["source_product"] + " 与 "
                    + item["candidate_product"] + " 的复配关联是否适用于该客户"),
            due_date=now, kind="action", priority="B",
            note=("\n".join([
                "【存量客户增长·内部技术复核】",
                "growth_version=" + VERSION,
                "growth_evidence_key=" + item["evidence_key"],
                "源产品=" + item["source_product"],
                "待核产品=" + item["candidate_product"],
                "仅基于产品目录中的明确复配关系；客户未确认需求或应用适配。",
                "禁止直接生成外发、报价、样品承诺或客户联系方式。",
            ])),
            is_send=False,
            task_type="existing_customer_technical_fit_review",
            trigger_type="existing_customer_growth_review",
            trigger_at=now, requires_approval=False, auto_policy="human_review",
            policy={"channel": "any", "requires_approval": False,
                    "allow_channel_switch": False},
        )
        SV.log_change(conn, "tasks", tid, "status", None, "open",
                      reason=f"{VERSION}：已验证复配目录关系产生一次性内部核查任务；不触达客户",
                      actor=actor)
        created.append({"task_id": tid, **item})
    return {"version": VERSION, "mode": "safe_write",
            "created": created, "created_count": len(created),
            "never_prepares_or_sends_messages": True}

