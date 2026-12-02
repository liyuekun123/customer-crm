"""Bounded internal research plan for Lanjing's historical-company pool.

Historical Luoke accounts are background leads, NEVER permission to contact.
This lane only researches official websites and stages *unverified* contacts;
it never creates or dispatches email/WhatsApp messages.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from zoneinfo import ZoneInfo

import company_runtime_scope as SCOPE
import customer_knowledge_service as KNOWLEDGE
import crm_contact_research_service as CONTACT_RESEARCH
from db import IdGen, get_conn, now_str

VERSION = "lanjing-pool-research-v2"
PREFIX = "【澜晶客户池官网研究】"
PLAN_LIMIT = 150
DAILY_MAX = 50
BATCH_LIMIT = 3
EXCLUDED_COUNTRIES = {"俄罗斯", "russia", "russian federation", "伊朗", "iran"}
# A directory listing must not be treated as the company's own official site.
THIRD_PARTY_DOMAIN_SUFFIXES = (
    "indiamart.com", "tradeindia.com", "alibaba.com", "made-in-china.com",
    "linkedin.com", "facebook.com", "yellowpages.com", "kompass.com",
)
PEER_MARKERS = ("同业", "竞争", "competitor", "稳定剂生产商", "抗氧剂生产商", "uv吸收剂生产商")
FIT_MARKERS = ("masterbatch", "母粒", "compound", "配混", "改性", "塑料添加剂", "plastic", "聚合物")
SECONDARY_MARKERS = ("distributor", "分销", "经销", "进口商", "塑料", "线缆", "涂料", "旋塑", "树脂",
                     "化学品贸易", "chemical trading", "polymer additives")
SUPPRESSION_MARKERS = (
    "buy our needs from the local market", "we buy our needs from the local market",
    "we only buy locally", "please do not contact", "don't contact us",
    "do not contact us", "not interested", "we don't need", "we don’t need",
    "we do not need", "we don't use", "we do not use", "we only buy direct from",
    "we only purchase directly from manufacturers", "if we need your product",
    "停止联系", "不再联系", "不再开发", "明确本地购买", "固定供应商不考虑",
)
QUOTE_REQUEST = re.compile(
    r"please.{0,85}(?:quote|quotation|price|rates?|offer)|"
    r"(?:share|send).{0,60}(?:price|rates?|quotation)|"
    r"(?:quotation|price|rates?).{0,60}(?:container|kg|ton|fcl)|"
    r"报价|询价|询盘|索价|采购价格|明确询价", re.I
)
SAMPLE_REQUEST = re.compile(
    r"sample.{0,80}(?:test|request|courier|receive|send)|"
    r"(?:test|request|courier|receive|send).{0,80}samples?|"
    r"样品(?:费|已收|收到|测试|寄送|申请|寄出)|试样", re.I
)
TECHNICAL_REQUEST = re.compile(
    r"\b(?:tds|sds|msds|coa|cas)\b|test reports|technical data|technical specifications|"
    r"技术资料|技术评估|检测报告|资料索取|采购负责人", re.I
)
AUTOMATED_REPLY = re.compile(r"自动回复|automatic reply|out.of.office|auto.?reply|休假自动回复", re.I)
SUPPLIER_MODEL_CONFLICT = re.compile(
    r"(?:only|exclusively).{0,65}(?:manufacturer|production|producer)|"
    r"(?:only|exclusively).{0,80}manufacture directly|"
    r"(?:just|solely).{0,30}trader|"
    r"not be competitive with manufacturers|"
    r"只接受.*?(?:工厂|生产商)",re.I
)


def _now() -> dt.datetime:
    return dt.datetime.now(ZoneInfo("Asia/Shanghai"))


def _guard(conn) -> None:
    if SCOPE.active_company() != "LANJING":
        raise RuntimeError("Lanjing pool research is not permitted in Luoke")
    import database_access as DB_ACCESS
    if DB_ACCESS.db_dialect(conn) == "postgresql":
        from postgres_config import postgres_config
        postgres_config(require=True)
        return
    database = conn.execute("PRAGMA database_list").fetchone()[2]
    if not database or database != str(SCOPE.LANJING_DB.resolve()):
        raise RuntimeError("Lanjing pool research requires the isolated production database")


def _rank(customer: dict) -> int:
    category = str(customer.get("customer_type") or "").lower()
    country = str(customer.get("country") or "").strip().casefold()
    if country in EXCLUDED_COUNTRIES or any(x in category for x in PEER_MARKERS):
        return -1
    domain=str(customer.get("domain") or "").strip().lower()
    host=domain.split("://")[-1].split("/",1)[0].split(":",1)[0].removeprefix("www.")
    if (not domain or not str(customer.get("name") or "").strip()
            or any(host==d or host.endswith("."+d) for d in THIRD_PARTY_DOMAIN_SUFFIXES)):
        return -1
    return (100 if any(x in category for x in FIT_MARKERS) else
            65 if any(x in category for x in SECONDARY_MARKERS) else 0)


def _historical_research_allowed(legacy_customer_id: str, *, conn=None) -> bool:
    # Background research may reuse public identities; no historical contact
    # right, email verification or sales-history status is carried forward.
    try:
        h = KNOWLEDGE.history(legacy_customer_id, max_evidence=120)
    except Exception:
        return False
    # A latest direct customer reply can express a clear stop even if the
    # frozen legacy exclusion flag was not updated. Deprioritize those accounts
    # rather than inventing a new-company prospecting opportunity.
    negative_direct_reply = any(
        x.get("direction") in {"in", "inbound"}
        and not AUTOMATED_REPLY.search(str(x.get("summary") or "")[:200])
        and any(term in " ".join(str(x.get("summary") or "").casefold().split())
                for term in SUPPRESSION_MARKERS)
        for x in h.get("evidence", [])
    )
    # Factory-direct objections are a current supplier-fit barrier. A newer
    # *explicit* quotation/sample request may supersede the objection for
    # internal research only; outreach still requires separate human review.
    direct_replies = [
        x for x in h.get("evidence", [])
        if x.get("direction") in {"in","inbound"}
        and x.get("evidence_kind")=="customer_reply"
        and not AUTOMATED_REPLY.search(str(x.get("summary") or "")[:160])
    ]
    last_factory_objection = max((
        str(x.get("observed_at") or "")
        for x in direct_replies if SUPPLIER_MODEL_CONFLICT.search(str(x.get("summary") or ""))
    ),default="")
    last_real_demand = max((
        str(x.get("observed_at") or "")
        for x in direct_replies if (
            QUOTE_REQUEST.search(str(x.get("summary") or ""))
            or SAMPLE_REQUEST.search(str(x.get("summary") or ""))
        )
    ),default="")
    unresolved_factory_only = bool(
        last_factory_objection and last_real_demand <= last_factory_objection
    )
    owner_released=False
    if conn is not None:
        from lanjing_country_release_service import has_owner_release
        customer=conn.execute(
            """SELECT c.id,c.excluded FROM customers c
               JOIN lanjing_history_links l ON l.lanjing_customer_id=c.id
               WHERE l.legacy_customer_id=? AND COALESCE(c.merged_into,'')='' """,
            (legacy_customer_id,),
        ).fetchone()
        owner_released=bool(customer and not customer["excluded"]
                            and has_owner_release(conn,customer["id"]))
    company_hard=any(r.get("severity")=="hard_block" and r.get("channel")=="all"
                     and (not owner_released or
                          r.get("category") not in
                          {"legacy_exclusion_needs_review","legacy_do_not_send"})
                     for r in h.get("restrictions",[]))
    return not (
        negative_direct_reply or unresolved_factory_only or company_hard
        or (not owner_released and (
            h.get("historical_only", {}).get("excluded")
            or h.get("contact_eligibility") in {"blocked","needs_review"}
            or any(r.get("severity") in {"hard_block","manual_review_hold"}
                   for r in h.get("restrictions",[]))
        ))
    )


def _historical_priority(customer: dict) -> dict:
    """Rank *research* using actual, deduplicated Luoke progress evidence.

    Inbound customer demand outranks generic industry labels and outbound
    promotions. Scores do not qualify Lanjing contacts or authorize sends.
    """
    base = _rank(customer)
    result = {"score":base,"signals":[],"evidence_refs":[],
              "historical_only":True,"contact_authorization":False,
              "supplier_model_review_required":False,
              "buyer_request_evidence_count":0}
    try:
        h = KNOWLEDGE.history(customer["legacy_customer_id"], max_evidence=120)
    except Exception:
        return result
    best_by_date: dict[tuple[str,str],tuple[int,str]] = {}
    conflicting_model = False
    for e in h.get("evidence", []):
        summary = " ".join(str(e.get("summary") or "").split())
        kind = str(e.get("evidence_kind") or "")
        direction = str(e.get("direction") or "")
        date = str(e.get("observed_at") or "")[:10]
        points,signal = 0,""
        if kind == "customer_reply" and direction in ("in","inbound") and not AUTOMATED_REPLY.search(summary[:160]):
            if SUPPLIER_MODEL_CONFLICT.search(summary):
                conflicting_model = True
            if SAMPLE_REQUEST.search(summary):
                points,signal = 70,"客户样品/测试沟通"
            elif QUOTE_REQUEST.search(summary):
                points,signal = 58,"客户主动询价"
            elif TECHNICAL_REQUEST.search(summary):
                points,signal = 43,"客户索取技术资料"
            else:
                points,signal = 10,"客户人工回复"
        elif kind == "luoke_quote_reference_only":
            points,signal = 9,"历史报价参考"
        elif kind == "luoke_sales_event" and direction == "out":
            if SAMPLE_REQUEST.search(summary[:220]):
                points,signal = 12,"历史样品推进记录"
            elif "报价" in summary[:80] or "quote" in summary[:90].lower():
                points,signal = 7,"历史已发报价"
        elif kind == "legacy_customer_notes" and str(e.get("product_codes") or ""):
            points,signal = 5,"历史产品匹配线索"
        if not points:
            continue
        if date >= "2026-10-01":
            points += 8
        elif date >= "2026-09-01":
            points += 4
        # Knowledge projection can contain several copies of one inbound email.
        # One signal class/day gets only its strongest evidence, not duplicates.
        key = (signal, date or "undated")
        if points > best_by_date.get(key,(0,""))[0]:
            best_by_date[key] = (points,str(e.get("evidence_id") or ""))
    ranked = sorted(best_by_date.items(),key=lambda x:(-x[1][0],x[0][0]))
    for (_, _), (points,ref) in ranked[:5]:
        result["score"] += points
        if ref:result["evidence_refs"].append(ref)
    result["signals"] = list(dict.fromkeys(x[0][0] for x in ranked[:5]))
    result["buyer_request_evidence_count"] = sum(
        signal in {"客户样品/测试沟通","客户主动询价","客户索取技术资料"}
        for (signal,_),_ in ranked
    )
    if conflicting_model:
        result["supplier_model_review_required"] = True
        result["score"] = max(0,result["score"]-45)
        result["signals"].append("客户提出生产商/贸易商限制")
    return result


def _planned_slots(today: dt.datetime, *, length: int = PLAN_LIMIT) -> list[str]:
    # Slots are an internal AI queue, not human calendar commitments. Stable
    # midnight slots let a running worker immediately consume the day's budget
    # on EVERY calendar day, including weekends. This never creates outbound.
    out = []
    date = today.date()
    while len(out) < length:
        for index in range(DAILY_MAX):
            out.append(f"{date.isoformat()} 00:{index:02d}:00")
            if len(out) == length:
                break
        date += dt.timedelta(days=1)
    return out



def rebalance_open_slots(conn, *, current: dt.datetime | None = None) -> dict:
    """Migrate the old 16/day AI queue into the 50/day research schedule.

    Only unstarted internal research tasks are resequenced. Completed
    research, historical contact constraints and all outbound records remain
    untouched. This operation can be safely repeated within the same day.
    """
    _guard(conn)
    current = current or _now()
    today = current.date().isoformat()
    conn.execute("BEGIN IMMEDIATE")
    try:
        pending = [dict(x) for x in conn.execute(
            "SELECT id,due_date FROM tasks WHERE task_type='lanjing_pool_research' "
            "AND status='open' AND processing_state='pool_reserved' "
            "ORDER BY CASE priority WHEN 'A' THEN 0 ELSE 1 END, due_date, id"
        )]
        done_today = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE task_type='lanjing_pool_research' "
            "AND status='done' AND substr(updated_at,1,10)=?",(today,)
        ).fetchone()[0]
        # Completed jobs consume today's real daily quota, even if their
        # legacy due times were outside the new midnight AI schedule.
        quota_used = min(DAILY_MAX,done_today)
        slots = _planned_slots(
            current, length=max(PLAN_LIMIT, len(pending)+quota_used)
        )[quota_used:]
        changed = 0
        for task,due in zip(pending,slots):
            if task["due_date"] == due:
                continue
            n = conn.execute(
                "UPDATE tasks SET due_date=?,updated_at=? "
                "WHERE id=? AND status='open' AND processing_state='pool_reserved' "
                "AND due_date=?",
                (due,now_str(),task["id"],task["due_date"])
            ).rowcount
            if n != 1:
                raise RuntimeError("Concurrent research schedule modification")
            changed += 1
        conn.commit()
        return {"ok":True,"changed":changed,"queued":len(pending),
                "completed_today":done_today,
                "today_queue":sum(x.startswith(today+" ") for x in slots[:len(pending)]),
                "daily_limit":DAILY_MAX,"outbound_created":False}
    except Exception:
        conn.rollback()
        raise


def plan(conn, *, current: dt.datetime | None = None, cap: int = PLAN_LIMIT) -> dict:
    _guard(conn)
    current = current or _now()
    cap = max(1, min(int(cap), PLAN_LIMIT))
    exists = [
        dict(x) for x in conn.execute(
            "SELECT id,customer_id,due_date,status,processing_state FROM tasks "
            "WHERE task_type='lanjing_pool_research' ORDER BY created_at,id"
        )
    ]
    slots = _planned_slots(current)[:cap]
    scheduled = len([x for x in exists if x["status"] == "open"])
    available = max(0, cap - scheduled)
    if available == 0:
        return {"created":[],"scheduled":scheduled,"safe":True,"sent":False}
    used = {x["customer_id"] for x in exists if not (
        x["status"] == "cancelled" and x["processing_state"] == "pool_reprioritized")}
    rows = [dict(x) for x in conn.execute(
        """SELECT c.id,c.name,c.domain,c.country,c.customer_type,l.legacy_customer_id
           FROM customers c JOIN lanjing_history_links l ON l.lanjing_customer_id=c.id
           WHERE c.source_primary='shared_knowledge_luoke' AND c.status IN ('待开发','待人工审核')
             AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
             AND COALESCE(c.domain,'')<>''
             AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.customer_id=c.id AND t.status='open')
             AND NOT EXISTS (SELECT 1 FROM email_outbox e WHERE e.customer_id=c.id)
             AND NOT EXISTS (SELECT 1 FROM whatsapp_outbox w WHERE w.customer_id=c.id)
           ORDER BY c.id"""
    ) if x["id"] not in used]
    ranked = [(x,_historical_priority(x)) for x in rows if _rank(x) > 0]
    ranked.sort(key=lambda item:(
        -item[1].get("buyer_request_evidence_count",0),
        -item[1]["score"],item[0]["id"]))
    # Terminal tasks reserve their slot too. Completed or cancelled work
    # must never regenerate a same-day queue item every ten minutes.
    slots_taken = {x["due_date"] for x in exists if not (
        x["status"] == "cancelled" and x["processing_state"] == "pool_reprioritized")}
    completed_today = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE task_type='lanjing_pool_research' "
        "AND status='done' AND substr(updated_at,1,10)=?",
        (current.date().isoformat(),),
    ).fetchone()[0]
    slots_taken.update(slots[:min(DAILY_MAX, completed_today)])
    open_slots = [x for x in slots if x not in slots_taken]
    created = []
    generator = IdGen(conn, "tasks", "TSK")
    for customer,priority in ranked:
        if available <= 0 or not open_slots:
            break
        if not _historical_research_allowed(customer["legacy_customer_id"],conn=conn):
            continue
        due = open_slots.pop(0)
        task_id = generator.next()
        note = (
            f"{PREFIX}\n来源：经身份关联的历史公司资料，仅限公开官网背调。"
            "\n不继承洛可邮件、联系方式许可或往来进度；不得自动批准、排程或发送。"
            f"\n历史身份：{customer['legacy_customer_id']}；审核入口：澜晶客户详情。"
            "\n洛可历史研发优先级（只读信号，不是澜晶商机阶段）："
            +json.dumps(priority,ensure_ascii=False)[:950]
        )
        conn.execute(
            """INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,
                 status,is_send,task_type,auto_policy,requires_approval,
                 processing_state,created_at,updated_at,note)
               VALUES(?,?,'自动核实官网、助剂应用与采购联系人（仅研究）',?,
                      'action',?,'open',0,'lanjing_pool_research',
                      'human_review',0,'pool_reserved',?,?,?)""",
            (task_id, customer["id"], due,
             'A' if priority.get('buyer_request_evidence_count',0)>0 else 'B',
             now_str(), now_str(), note)
        )
        created.append({"id":task_id,"customer_id":customer["id"],
                        "name":customer["name"],"due":due})
        available -= 1
    conn.commit()
    return {"created":created,"scheduled":scheduled + len(created),
            "safe":True,"sent":False}


def reprioritize_open_plan(conn, *, current: dt.datetime | None = None,
                           limit: int = PLAN_LIMIT) -> dict:
    """One-time, idempotent resequencing of *our* unstarted research tasks.

    A prior low-quality assignment is cancelled with an audit reason, never
    deleted. Other customer tasks, real messages, and completed research are
    untouched. Historical progress is a priority signal, not outreach consent.
    """
    _guard(conn)
    current = current or _now()
    limit = max(1,min(int(limit), PLAN_LIMIT))
    current_rows = [dict(r) for r in conn.execute(
        """SELECT id,customer_id,due_date,processing_state,note,status
           FROM tasks WHERE task_type='lanjing_pool_research'
           ORDER BY id"""
    )]
    open_rows = [r for r in current_rows if r["status"]=="open"]
    if any(r["processing_state"]!="pool_reserved" for r in open_rows):
        return {"ok":False,"reason":"research_in_progress","updated":0}
    done_customer_ids = {r["customer_id"] for r in current_rows
                         if r["status"] == "done" or (r["status"] == "cancelled"
                         and r["processing_state"] != "pool_reprioritized")}
    customers = [dict(r) for r in conn.execute(
        """SELECT c.id,c.name,c.domain,c.country,c.customer_type,l.legacy_customer_id
           FROM customers c JOIN lanjing_history_links l ON l.lanjing_customer_id=c.id
           WHERE c.source_primary='shared_knowledge_luoke' AND c.status IN ('待开发','待人工审核')
             AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
             AND TRIM(COALESCE(c.domain,''))<>''
             AND NOT EXISTS (
                 SELECT 1 FROM tasks t WHERE t.customer_id=c.id AND t.status='open'
                   AND COALESCE(t.task_type,'')<>'lanjing_pool_research')
             AND NOT EXISTS (SELECT 1 FROM email_outbox e WHERE e.customer_id=c.id)
             AND NOT EXISTS (SELECT 1 FROM whatsapp_outbox w WHERE w.customer_id=c.id)
           ORDER BY c.id"""
    ) if r["id"] not in done_customer_ids]
    ranked = []
    for customer in customers:
        if _rank(customer) <= 0 or not _historical_research_allowed(customer["legacy_customer_id"],conn=conn):
            continue
        ranked.append((customer,_historical_priority(customer)))
    ranked.sort(key=lambda item:(
        -item[1].get("buyer_request_evidence_count",0),
        -item[1]["score"],item[0]["id"]))
    slots = _planned_slots(current)
    selected = ranked[:min(limit,len(slots))]
    selected_ids = {x["id"] for x,_ in selected}
    existing_by_customer = {r["customer_id"]:r for r in open_rows}
    generator = IdGen(conn,"tasks","TSK")
    changed,created,cancelled = [],[],[]
    for r in open_rows:
        if r["customer_id"] not in selected_ids:
            conn.execute(
                """UPDATE tasks SET status='cancelled',
                   processing_state='pool_reprioritized',
                   note=note||?,updated_at=? WHERE id=? AND status='open'
                   AND processing_state='pool_reserved'""",
                ("\n已由洛可历史实质采购证据优先级重排取代；未触达客户。",now_str(),r["id"]),
            )
            cancelled.append(r["id"])
    for index,(customer,score) in enumerate(selected):
        if index>=len(slots):break
        due = slots[index]
        tag = "\n历史实质采购信号（仅内部研究优先级）："+json.dumps(score,ensure_ascii=False)[:950]
        old = existing_by_customer.get(customer["id"])
        if old:
            if old["due_date"]!=due or "历史实质采购信号" not in str(old["note"]):
                conn.execute(
                    """UPDATE tasks SET due_date=?,priority='A',note=note||?,
                       updated_at=? WHERE id=? AND status='open' AND processing_state='pool_reserved'""",
                    (due, tag if "历史实质采购信号" not in str(old["note"]) else "",
                     now_str(),old["id"]),
                )
                changed.append({"task_id":old["id"],"customer":customer["name"],
                                "due":due,"score":score["score"]})
        else:
            tid=generator.next()
            conn.execute(
                """INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,
                      status,is_send,task_type,auto_policy,requires_approval,
                      processing_state,created_at,updated_at,note)
                   VALUES(?,?,'研究洛可历史采购需求并独立核验澜晶开发资格',?,
                          'action','A','open',0,'lanjing_pool_research',
                          'human_review',0,'pool_reserved',?,?,?)""",
                (tid,customer["id"],due,now_str(),now_str(),
                 PREFIX+"\n该任务只研究官网，不自动发信。\n历史关联："+customer["legacy_customer_id"]+tag),
            )
            created.append({"task_id":tid,"customer":customer["name"],
                            "due":due,"score":score["score"]})
    conn.commit()
    return {"ok":True,"selected_count":len(selected),"created":created,
            "rescheduled":changed,"cancelled":cancelled,"sent":False,
            "top_scores":[{"customer":x["name"],"customer_id":x["id"],
                           "score":s["score"],"signals":s["signals"]}
                          for x,s in selected]}


def _has_email_candidate(conn, customer_id: str) -> bool:
    # A phone-only result is not completion of the email-development lane.
    return bool(conn.execute(
        """SELECT 1 FROM contacts WHERE customer_id=?
           AND trim(COALESCE(email,''))<>''
           AND COALESCE(verify_result,'') NOT IN ('退信','封禁','无MX','语法非法')
           AND (COALESCE(is_do_not_send,0)=0 OR
                (verify_result='待核验' AND verify_note=? AND source LIKE 'Agent官网研究:%'))
           LIMIT 1""", (customer_id, CONTACT_RESEARCH.PENDING_VERIFY_NOTE),
    ).fetchone())


def reconcile_existing_contact_candidates(conn, *, current: dt.datetime | None = None,
                                         limit: int = 30) -> dict:
    """Close obsolete research waits when an independently checkable email exists.

    A saved Luoke mailbox is only a technical-verification candidate, not
    evidence that the company has been researched or that sending is allowed.
    MX failure reopens normal bounded research via recover_unfinished_research.
    """
    _guard(conn)
    current = current or _now()
    stamp = current.strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        """SELECT t.id,t.customer_id,c.domain FROM tasks t
           JOIN customers c ON c.id=t.customer_id
           WHERE t.task_type='lanjing_pool_research' AND t.status='open'
             AND t.processing_state IN ('pool_reserved','pool_retry','pool_evidence_review')
             AND c.excluded=0 AND c.status IN ('待开发','待人工审核')
             AND COALESCE(c.merged_into,'')=''
           ORDER BY t.due_date,t.id LIMIT ?""", (max(0,min(int(limit),100)),)
    ).fetchall()
    changed=[]
    for row in rows:
        domain=str(row["domain"] or "").strip().lower().removeprefix("www.")
        domain=domain.split("://")[-1].split("/",1)[0]
        if not domain or not _has_email_candidate(conn,row["customer_id"]):
            continue
        contacts=conn.execute(
            """SELECT id,email,source,verify_result,is_do_not_send,verify_note
               FROM contacts WHERE customer_id=? AND trim(COALESCE(email,''))<>''
                 AND COALESCE(verify_result,'') NOT IN ('退信','封禁','无MX','语法非法')
               ORDER BY id""",(row["customer_id"],)
        ).fetchall()
        candidate=None
        for contact in contacts:
            addr=str(contact["email"] or "").strip().lower()
            host=addr.rsplit("@",1)[-1]
            source=str(contact["source"] or "")
            if not (host==domain or host.endswith("."+domain)):
                continue
            if not source.startswith(("LUOKE_SAVED_CONTACT:","Agent官网研究:")):
                continue
            if contact["is_do_not_send"] and not (
                source.startswith("Agent官网研究:")
                and contact["verify_result"]=="待核验"
                and contact["verify_note"]==CONTACT_RESEARCH.PENDING_VERIFY_NOTE
            ):
                continue
            candidate=contact
            break
        if candidate is None:
            continue
        summary=json.dumps({"status":"actionable_contact_found",
                            "source":"previously_saved_candidate",
                            "contact_id":candidate["id"]},ensure_ascii=False)
        updated=conn.execute(
            """UPDATE tasks SET status='done',kind='action',is_send=0,
                 processing_state='completed',done_at=?,last_worker_at=?,
                 next_worker_at=NULL,updated_at=?,
                 action='已有同域联系人邮箱，转入独立核验与首封审核流程',
                 note=COALESCE(note,'')||? WHERE id=? AND status='open'""",
            (stamp,stamp,stamp,"\n官网背调结果："+summary+
             "\n【自动续接】沿用原联系人来源，不声明官网已核实，也不自动批准或发送。",row["id"])
        ).rowcount
        if updated:
            changed.append({"task_id":row["id"],"customer_id":row["customer_id"],
                            "contact_id":candidate["id"]})
    if changed:
        conn.commit()
    return {"count":len(changed),"items":changed,"sent":False}


def _research_continuation(conn, task_id: str, summary: dict, current: dt.datetime) -> dict:
    row = dict(conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())
    attempt = int(row.get("attempt_index") or 0) + 1
    complete = _has_email_candidate(conn, row["customer_id"])
    state = "completed" if complete else "pool_retry" if attempt < 3 else "pool_evidence_review"
    due = (current + dt.timedelta(hours=6 if attempt == 1 else 48)).strftime("%Y-%m-%d %H:%M:%S")
    if state == "pool_evidence_review":
        due = (current + dt.timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    action = ("官网联系人已入核验链路" if complete else
              "Agent 重试官网联系人研究" if state == "pool_retry" else
              "Agent 复核官网访问或联系人证据变化（已达自动重试上限）")
    continuation = {
        "version": "pool-continuation-v1", "attempt": attempt, "max_attempts": 3,
        "state": state, "owner": "Agent", "next_check": None if complete else due,
        "success": "取得同一主体官网来源的有效邮箱候选后进入独立核验；仍需人工审批",
        "failure": "最多三次密集研究；仍无邮箱由 Agent 每30天复核官网变化，不伪报完成、不自动发送",
    }
    stamp = current.strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        """UPDATE tasks SET status=?,processing_state=?,kind=?,is_send=0,
           action=?,due_date=?,attempt_index=?,max_attempts=3,last_worker_at=?,
           next_worker_at=?,done_at=?,updated_at=?,note=? WHERE id=? AND status='open'""",
        ("done" if complete else "open", state, "action" if complete else "waiting",
         action, row["due_date"] if complete else due, attempt, stamp,
         None if complete else due, stamp if complete else None, stamp,
         str(row.get("note") or "") + "\n官网背调结果：" + json.dumps(summary,ensure_ascii=False)[:4000]
         + "\n后续处理：" + json.dumps(continuation,ensure_ascii=False), task_id),
    )
    return continuation


def recover_unfinished_research(conn, *, current: dt.datetime | None = None,
                                apply: bool = False) -> dict:
    """Repair only machine-completed research without an email or business successor."""
    _guard(conn)
    current = current or _now()
    rows = conn.execute(
        """SELECT t.* FROM tasks t JOIN customers c ON c.id=t.customer_id
           JOIN lanjing_history_links l ON l.lanjing_customer_id=c.id
           WHERE t.task_type='lanjing_pool_research' AND t.status='done'
             AND t.processing_state='completed'
             AND c.status='待开发' AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS(SELECT 1 FROM tasks n WHERE n.customer_id=c.id AND n.status='open')
             AND NOT EXISTS(SELECT 1 FROM email_outbox e WHERE e.customer_id=c.id)
             AND NOT EXISTS(SELECT 1 FROM whatsapp_outbox w WHERE w.customer_id=c.id)
           ORDER BY t.priority,t.due_date,t.id"""
    ).fetchall()
    slots = _planned_slots(current)
    items = []
    for raw in rows:
        task = dict(raw)
        if _has_email_candidate(conn, task["customer_id"]):
            continue
        try:
            summary = json.JSONDecoder().raw_decode(task["note"].rsplit("官网背调结果：",1)[1])[0]
        except (ValueError,IndexError,TypeError):
            continue
        if summary.get("status") not in {"needs_manual_review","no_contact_found","non_actionable_contact_only","actionable_contact_found"}:
            continue
        link = conn.execute("SELECT legacy_customer_id FROM lanjing_history_links WHERE lanjing_customer_id=?",
                            (task["customer_id"],)).fetchone()
        if not link or not _historical_research_allowed(link[0],conn=conn):
            continue
        due = max(slots[min(len(items),len(slots)-1)], current.strftime("%Y-%m-%d %H:%M:%S"))
        attempts = max(1,int(task.get("attempt_index") or 0))
        state = "pool_retry" if attempts < 3 else "pool_evidence_review"
        if attempts >= 3:
            due = (current+dt.timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
        if apply:
            conn.execute(
                """UPDATE tasks SET status='open',kind='waiting',is_send=0,
                   processing_state=?,attempt_index=?,max_attempts=3,
                   due_date=?,next_worker_at=?,done_at=NULL,updated_at=?,
                   action='Agent 补查未完成的官网联系人研究',
                   note=note||? WHERE id=? AND status='done' AND processing_state='completed'""",
                (state,attempts,due,due,now_str(),"\n【研究闭环修复】未取得可用邮箱或候选后续核验失败；由 Agent 补查官网，"
                 "成功转联系人核验，失败有限重试后进入证据复核。未触达客户。",task["id"]),
            )
        items.append({"task_id":task["id"],"customer_id":task["customer_id"],"due":due,
                      "previous_result":summary["status"]})
    if apply:
        conn.commit()
    return {"count":len(items),"items":items,"applied":apply,"sent":False}


def run_once(*, current: dt.datetime | None = None, research_fn=None,
             create_plan: bool = True) -> dict:
    conn = get_conn()
    try:
        _guard(conn)
        current = current or _now()
        # P2: old weekday-only plan rows would otherwise sit due on Monday
        # through an entire weekend. Move only unstarted INTERNAL research
        # tasks to safe weekend slots (per-day 50 cap), preserving task IDs.
        weekend_rebalance = (
            rebalance_open_slots(conn,current=current)
            if create_plan and current.weekday() >= 5
            else {"changed":0,"weekend":False}
        )
        existing_candidates=(
            reconcile_existing_contact_candidates(conn,current=current)
            if create_plan else {"count":0}
        )
        recovery = recover_unfinished_research(conn,current=current,apply=True) if create_plan else {"count":0}
        planning = plan(conn, current=current) if create_plan else {"created":[]}
        planning["reconciled_existing_candidates"] = existing_candidates
        planning["recovered_unfinished"] = recovery
        planning["weekend_rebalance"] = weekend_rebalance
        day_start = current.date().isoformat() + " 00:00:00"
        day_end = current.date().isoformat() + " 23:59:59"
        completed_today = conn.execute(
            """SELECT COUNT(*) FROM tasks WHERE task_type='lanjing_pool_research'
               AND ((status='done' AND updated_at BETWEEN ? AND ?)
                    OR last_worker_at BETWEEN ? AND ?)""",
            (day_start, day_end, day_start, day_end),
        ).fetchone()[0]
        if completed_today >= DAILY_MAX:
            return {"ok":True,"version":VERSION,"planning":planning,
                    "action":"daily_cap","sent":False}
        task = conn.execute(
            """SELECT t.id,t.customer_id,t.due_date,c.excluded,c.status
               FROM tasks t JOIN customers c ON c.id=t.customer_id
               WHERE t.task_type='lanjing_pool_research' AND t.status='open'
                 AND t.due_date<=? AND t.processing_state IN ('pool_reserved','pool_retry','pool_evidence_review')
               ORDER BY CASE t.priority WHEN 'A' THEN 0 ELSE 1 END,
                        t.due_date,t.id LIMIT 1""",
            (current.strftime("%Y-%m-%d %H:%M:%S"),),
        ).fetchone()
        if not task:
            return {"ok":True,"version":VERSION,"planning":planning,
                    "action":"future_plan","sent":False}
        task = dict(task)
        # Technical review cases may receive internal evidence gathering.
        # Their customer status and outreach hold stay unchanged.
        link = conn.execute("SELECT legacy_customer_id FROM lanjing_history_links WHERE lanjing_customer_id=?",
                            (task["customer_id"],)).fetchone()
        if (task["excluded"] or task["status"] not in {"待开发","待人工审核"}
                or not link or not _historical_research_allowed(link[0],conn=conn)):
            conn.execute(
                "UPDATE tasks SET status='cancelled',updated_at=? WHERE id=?",
                (now_str(),task["id"]),
            )
            conn.commit()
            return {"ok":True,"action":"disqualified","task_id":task["id"],"sent":False}
        # Persist planning/rebalance/recovery updates before official-site crawling.
        conn.commit()
        result = CONTACT_RESEARCH.research_customer_contacts(
            conn,task["customer_id"],research_fn=research_fn,
            allow_official_referral=True
        )
        summary = {
            "status":result.get("status"),"created_contacts":result.get("created_count",0),
            "actionable_unverified_contacts":result.get("actionable_created_count",0),
            "official_evidence":(result.get("official_evidence") or [])[:4],
            "errors":(result.get("errors") or [])[:3],
        }
        continuation = _research_continuation(conn, task["id"], summary, current)
        conn.commit()
        return {"ok":True,"version":VERSION,"planning":planning,
                "action":"researched","task_id":task["id"],
                "customer_id":task["customer_id"],"summary":summary,"continuation":continuation,
                "outbound_created":False,"sent":False}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def run_batch(*, current: dt.datetime | None = None,
              research_fn=None, limit: int = BATCH_LIMIT) -> dict:
    """Run a small bounded research batch within one Orchestrator cycle.

    Each customer is a separate commit; network errors remain visible instead
    of aborting the whole orchestration. Never dispatches messages.
    """
    current = current or _now()
    limit = max(1,min(int(limit),BATCH_LIMIT))
    results = []
    for index in range(limit):
        try:
            item = run_once(current=current,research_fn=research_fn,
                            create_plan=(index==0))
        except Exception as exc:
            results.append({"ok":False,"action":"research_failed",
                            "error":f"{type(exc).__name__}: {exc}"[:350],
                            "sent":False})
            break
        results.append(item)
        if item.get("action") not in {"researched","disqualified"}:
            break
    return {"ok":all(x.get("ok") for x in results),"version":VERSION,
            "results":results,"researched":sum(x.get("action")=="researched" for x in results),
            "sent":False,"outbound_created":False}


def status(conn, *, current: dt.datetime | None = None) -> dict:
    _guard(conn)
    current = current or _now()
    date = current.date().isoformat()
    rows = [dict(r) for r in conn.execute(
        """SELECT status,COUNT(*) AS total FROM tasks
           WHERE task_type='lanjing_pool_research' GROUP BY status"""
    )]
    counts = {r["status"]:r["total"] for r in rows}
    done_today = conn.execute(
        """SELECT COUNT(*) FROM tasks WHERE task_type='lanjing_pool_research'
           AND status='done' AND substr(updated_at,1,10)=?""",(date,)
    ).fetchone()[0]
    due = conn.execute(
        """SELECT COUNT(*) FROM tasks WHERE task_type='lanjing_pool_research'
           AND status='open' AND processing_state IN ('pool_reserved','pool_retry','pool_evidence_review')
           AND due_date<=?""",(current.strftime("%Y-%m-%d %H:%M:%S"),)
    ).fetchone()[0]
    return {"version":VERSION,"total_pool":conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],
            "planned_open":counts.get("open",0),"researched_total":counts.get("done",0),
            "cancelled":counts.get("cancelled",0),"research_due_now":due,
            "researched_today":done_today,"daily_limit":DAILY_MAX,
            "batch_limit":BATCH_LIMIT,"outreach_approved":False}
