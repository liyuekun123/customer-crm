"""P1-03 deterministic executors for structured Opportunity Tasks.

This module mutates only internal CRM state/tasks.  It never creates customer-facing
copy, outboxes, approvals, schedules, or sends.  Customer-facing opportunity actions
remain owned by the Draft worker and the AI Provider boundary.
"""
from __future__ import annotations

import datetime
import json
from typing import Any

from db import IdGen, now_str
from importers import common as C
import inbound_reply_task_service as IRTS
import opportunity_service as OPS
import opportunity_task_service as OTS
import prospect_website_research as PWR
import inbound_buyer_background_service as INBOUND_BACKGROUND
import multi_sales_inquiry_provenance_m707 as INBOUND_PROVENANCE
import services as SV

VERSION = "opportunity-executor-v1"
_RESEARCH_RETRY_MARKER = "【Opportunity公司背调自动重试】"
_WAIT_SENT_RETRY_MARKER = "【Opportunity发送证据自动复核】"


def _dt(value: Any) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(str(value).strip()[:19])
    except (TypeError, ValueError):
        return None


def _task(conn, task_id: str) -> dict:
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise RuntimeError(f"task_not_found:{task_id}")
    return dict(row)


def _complete(conn, task: dict, *, worker_id: str, reason: str) -> bool:
    before = dict(task)
    now = now_str()
    cur = conn.execute(
        """UPDATE tasks SET status='done',done_at=?,processing_state='done',worker_state='done',
           claimed_by=NULL,claimed_at=NULL,lease_until=NULL,next_worker_at=NULL,updated_at=?
           WHERE id=? AND status='open' AND claimed_by=?""",
        (now, now, task["id"], worker_id),
    )
    if cur.rowcount != 1:
        return False
    after = conn.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
    SV.log_changes(
        conn, "tasks", task["id"], before, dict(after) if after else {},
        reason=reason, actor="opportunity_worker",
    )
    return True


def _reschedule(conn, task: dict, *, worker_id: str, days: int, marker: str,
                reason: str) -> dict:
    before = dict(task)
    target = (datetime.datetime.now() + datetime.timedelta(days=max(1, days))).replace(
        hour=10, minute=0, second=0, microsecond=0
    )
    due = target.strftime("%Y-%m-%d %H:%M:%S")
    note = str(task.get("note") or "").rstrip()
    attempt = note.count(marker) + 1
    note = (note + "\n" + f"{marker}第{attempt}次：{reason}；下次 {due} 自动复核。禁止自动外发。").strip()
    now = now_str()
    cur = conn.execute(
        """UPDATE tasks SET due_date=?,trigger_at=?,next_worker_at=?,note=?,
           processing_state='idle',worker_state='pending',claimed_by=NULL,claimed_at=NULL,
           lease_until=NULL,updated_at=? WHERE id=? AND status='open' AND claimed_by=?""",
        (due, due, due, note, now, task["id"], worker_id),
    )
    if cur.rowcount != 1:
        return {"executed": False, "action": "opportunity_reschedule_failed", "reason": "task_changed"}
    after = conn.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
    SV.log_changes(
        conn, "tasks", task["id"], before, dict(after) if after else {},
        reason=f"{VERSION}：{reason}，自动顺延 {days} 天", actor="opportunity_worker",
    )
    return {
        "executed": True, "action": "opportunity_rescheduled", "task_id": task["id"],
        "next_worker_at": due, "retry_attempt": attempt, "created_outbox": False,
    }


def _gate_human(conn, task: dict, *, worker_id: str, reason: str) -> dict:
    before = dict(task)
    now = now_str()
    cur = conn.execute(
        """UPDATE tasks SET processing_state='needs_human',worker_state='needs_human',
           claimed_by=NULL,claimed_at=NULL,lease_until=NULL,next_worker_at=NULL,updated_at=?
           WHERE id=? AND status='open' AND claimed_by=?""",
        (now, task["id"], worker_id),
    )
    if cur.rowcount != 1:
        return {"executed": False, "action": "opportunity_human_gate_failed", "reason": "task_changed"}
    after = conn.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
    SV.log_changes(conn, "tasks", task["id"], before, dict(after) if after else {}, reason=reason, actor="opportunity_worker")
    return {"executed": True, "action": "opportunity_needs_human", "reason": reason, "created_outbox": False}


def _materialize_next(conn, opp_id: str) -> dict:
    return OTS.materialize_opportunity(conn, opp_id, actor="opportunity_worker")


def _source_candidate(conn, opp: dict) -> dict | None:
    cid = str(opp.get("source_candidate_id") or "").strip()
    if not cid:
        row = conn.execute(
            """SELECT * FROM prospect_candidates WHERE crm_customer_id=?
               ORDER BY updated_at DESC,id DESC LIMIT 1""", (opp["customer_id"],)
        ).fetchone()
    else:
        row = conn.execute("SELECT * FROM prospect_candidates WHERE id=?", (cid,)).fetchone()
    return dict(row) if row else None


def _stored_profile(conn, candidate: dict) -> str:
    cid = candidate["id"]
    evidence = [dict(r) for r in conn.execute(
        """SELECT source_url,source_title,raw_text,confidence,evidence_type
           FROM prospect_evidence WHERE candidate_id=?
           ORDER BY confidence DESC,created_at DESC,id DESC LIMIT 6""", (cid,)
    ).fetchall()]
    matches = [dict(r) for r in conn.execute(
        """SELECT product_code,match_type,match_score,reason,evidence_count
           FROM prospect_product_matches WHERE candidate_id=? AND match_type<>'negative'
           ORDER BY match_score DESC,evidence_count DESC,product_code LIMIT 8""", (cid,)
    ).fetchall()]
    lines = [
        "【V3 Opportunity 自动背调摘要】",
        f"公司：{candidate.get('company_name') or ''}",
        f"官网：{candidate.get('website') or candidate.get('domain') or ''}",
        f"公司类型：{candidate.get('company_type') or '未确认'}",
        f"buyer_fit：{candidate.get('buyer_fit') or 'unknown'}",
        f"buyer_fit_reason：{candidate.get('buyer_fit_reason') or ''}",
    ]
    description = str(candidate.get("description") or "").strip()
    if description:
        lines.append("公开描述：" + " ".join(description.split())[:1200])
    if matches:
        lines.append("产品相关证据：" + "；".join(
            f"{m['product_code']}({m['match_type']}, {m['reason']})" for m in matches[:6]
        ))
    for e in evidence[:5]:
        text = " ".join(str(e.get("raw_text") or "").split())[:700]
        if text:
            lines.append(f"来源 {e.get('source_url') or '-'}：{text}")
    return "\n".join(x for x in lines if x.strip()) if (description or evidence or matches) else ""


def _live_profile(conn, candidate: dict) -> tuple[str, dict]:
    website = str(candidate.get("website") or candidate.get("domain") or "").strip()
    if not website:
        return "", {"status": "missing_official_website"}
    products = [dict(r) for r in conn.execute(
        "SELECT * FROM discovery_products WHERE is_active=1 ORDER BY product_code"
    ).fetchall()]
    research = PWR.research_website(website, products)
    pages = research.get("pages") or []
    if not pages:
        return "", research
    excerpts = []
    for p in pages[:4]:
        text = " ".join(str(p.get("text") or "").split())[:850]
        if text:
            excerpts.append(f"来源 {p.get('url') or '-'}：{text}")
    lines = [
        "【V3 Opportunity 官网自动背调】",
        f"官网：{research.get('website') or website}",
        f"公司类型：{research.get('company_type') or candidate.get('company_type') or '未确认'}",
        "应用关键词：" + ", ".join(research.get("application_keywords") or []),
        "产品关键词：" + ", ".join(research.get("product_keywords") or []),
        *excerpts,
    ]
    return "\n".join(x for x in lines if not x.endswith("：") and x.strip()), research


def execute_research_company(conn, task: dict, *, worker_id: str) -> dict:
    opp = OPS.get_opportunity(conn, task["opportunity_id"])
    customer = conn.execute("SELECT * FROM customers WHERE id=?", (opp["customer_id"],)).fetchone()
    customer = dict(customer) if customer else {}
    if INBOUND_BACKGROUND.PROFILE_MARKER in str(customer.get("profile_md") or ""):
        if opp.get("stage") not in {"trial","negotiating","won","lost"}:
            if not _complete(
                conn,task,worker_id=worker_id,
                reason=f"{VERSION}：真实新询盘已有带来源的初查记录；"
                       "法律主体未确认不阻止报价前普通沟通，交易合规另行处理",
            ):
                return {"executed":False,"action":"opportunity_research_company",
                        "reason":"task_changed"}
            return {"executed":True,
                    "action":"opportunity_inquiry_preliminary_research_complete",
                    "company_identity_verified":False,
                    "next":_materialize_next(conn,opp["id"]),
                    "created_outbox":False}
        if "【AI初查已完成】" not in str(task.get("note") or ""):
            conn.execute(
                """UPDATE tasks SET action=?,note=COALESCE(note,'') || ?,
                   updated_at=? WHERE id=? AND status='open' AND claimed_by=?""",
                ("审核新询盘AI背调：确认企业主体与最终目的地",
                 "\n【AI初查已完成】已依据原始询盘及公开资料初查；法律主体与"
                 "最终目的地仍待独立核实；禁止自动触达。",
                 now_str(),task["id"],worker_id),
            )
        return _gate_human(
            conn,task,worker_id=worker_id,
            reason=f"{VERSION}：新询盘AI初步背调已有结果，等待核实法律主体与目的地；"
                   "不能将AI摘录误判为已验证公司背景",
        )
    if str(customer.get("profile_md") or "").strip():
        if not _complete(conn, task, worker_id=worker_id, reason=f"{VERSION}：客户已有 profile_md，无需重复背调"):
            return {"executed": False, "action": "opportunity_research_company", "reason": "task_changed"}
        return {"executed": True, "action": "opportunity_company_profile_reused", "next": _materialize_next(conn, opp["id"]), "created_outbox": False}

    candidate = _source_candidate(conn, opp)
    if not candidate:
        if str(customer.get("source_primary") or "") == "Email Inquiry":
            try:
                research=INBOUND_BACKGROUND.research(conn,customer)
            except Exception as exc:
                # A transient public search error must never create a fresh
                # opportunity task or claim that the buyer was verified.
                return _reschedule(
                    conn,task,worker_id=worker_id,days=1,
                    marker=_RESEARCH_RETRY_MARKER,
                    reason=f"新询盘初查暂不可用：{type(exc).__name__}: {str(exc)[:160]}",
                )
            if not research.get("ok"):
                return _gate_human(
                    conn,task,worker_id=worker_id,
                    reason=f"{VERSION}：新询盘来源需要复核：{research.get('reason') or 'unknown'}",
                )
            try:
                inbound_proof=INBOUND_PROVENANCE.verify(
                    conn,research["inbound_id"],allow_applied=True,
                    expected_customer_id=customer["id"])
                if inbound_proof["owner_user_id"]!=customer.get("owner_user_id"):
                    raise INBOUND_PROVENANCE.InquiryProvenanceError(
                        "询盘研究期间客户负责人改变")
            except INBOUND_PROVENANCE.InquiryProvenanceError:
                return _gate_human(
                    conn,task,worker_id=worker_id,
                    reason=f"{VERSION}：原始来信或客户归属在背调后变化，"
                           "人工复核前不写入旧研究结果")
            before=dict(customer)
            profile=(str(customer.get("profile_md") or "").rstrip()+"\n\n"
                     +research["report"]).strip()
            updated=conn.execute(
                """UPDATE customers SET profile_md=?,updated_at=?
                   WHERE id=? AND owner_user_id=? AND excluded=0
                     AND merged_into IS NULL""",
                (profile,now_str(),customer["id"],
                 inbound_proof["owner_user_id"]),
            ).rowcount
            if updated!=1:
                return _gate_human(
                    conn,task,worker_id=worker_id,
                    reason=f"{VERSION}：询盘客户归属变更，初步研究不能写回")
            after=dict(conn.execute(
                "SELECT * FROM customers WHERE id=?",(customer["id"],)
            ).fetchone())
            SV.log_changes(
                conn,"customers",customer["id"],before,after,
                reason=f"{VERSION}：AI询盘分类和有限公开检索自动生成带来源的初查结论；主体未独立核实",
                actor="opportunity_worker",
            )
            if opp.get("stage") not in {"trial","negotiating","won","lost"}:
                if not _complete(
                    conn,task,worker_id=worker_id,
                    reason=f"{VERSION}：真实询盘的初步资料研究已完成；"
                           "身份核验不是报价和普通跟进的必要条件",
                ):
                    return {"executed":False,"action":"opportunity_research_company",
                            "reason":"task_changed"}
                return {
                    "executed":True,
                    "action":"opportunity_inquiry_preliminary_research_complete",
                    "ai_classification_used":research["ai_classification_used"],
                    "company_identity_verified":False,
                    "web_search_clues":len(research["search_results"]),
                    "next":_materialize_next(conn,opp["id"]),
                    "created_outbox":False,
                }
            task_before=dict(task)
            conn.execute(
                """UPDATE tasks SET action=?,note=COALESCE(note,'') || ?,
                   updated_at=? WHERE id=? AND status='open' AND claimed_by=?""",
                (
                    "审核新询盘AI背调：确认企业主体与最终目的地",
                    "\n【AI初查已完成】"+research["review_reason"]
                    +f"；原始来信 {research['inbound_id']}"
                    +"；已发送历史："+", ".join(research["actual_sent_ids"])
                    +"；公网线索："+str(len(research["search_results"]))
                    +"，查询异常："+str(len(research["search_errors"]))
                    +"。不得自动发送或自动确认工商主体。",
                    now_str(),task["id"],worker_id,
                ),
            )
            if conn.total_changes:
                task_after=dict(conn.execute(
                    "SELECT * FROM tasks WHERE id=?",(task["id"],)
                ).fetchone())
                SV.log_changes(
                    conn,"tasks",task["id"],task_before,task_after,
                    reason=f"{VERSION}：新询盘自动初查有结果，改为主体身份审核而非每日循环背调",
                    actor="opportunity_worker",
                )
            gated=_gate_human(
                conn,task,worker_id=worker_id,
                reason=research["review_reason"],
            )
            return {
                **gated,
                "action":"opportunity_inquiry_preliminary_research_complete",
                "ai_classification_used":research["ai_classification_used"],
                "company_identity_verified":False,
                "web_search_clues":len(research["search_results"]),
                "created_outbox":False,
            }
        return _reschedule(conn, task, worker_id=worker_id, days=1, marker=_RESEARCH_RETRY_MARKER, reason="商机缺少可追溯 Prospect 来源，等待新的来源证据")
    profile = _stored_profile(conn, candidate)
    research = {"status": "persisted_evidence"}
    if not profile:
        try:
            profile, research = _live_profile(conn, candidate)
        except Exception as exc:
            return _reschedule(conn, task, worker_id=worker_id, days=1, marker=_RESEARCH_RETRY_MARKER, reason=f"官网背调暂时失败：{str(exc)[:220]}")
    if not profile:
        return _reschedule(conn, task, worker_id=worker_id, days=1, marker=_RESEARCH_RETRY_MARKER, reason="官网/历史证据暂不足以形成可审计公司画像")

    before = dict(customer)
    new_type = customer.get("customer_type") or candidate.get("company_type") or research.get("company_type")
    conn.execute(
        "UPDATE customers SET profile_md=?,customer_type=?,updated_at=? WHERE id=?",
        (profile, new_type, now_str(), opp["customer_id"]),
    )
    after = conn.execute("SELECT * FROM customers WHERE id=?", (opp["customer_id"],)).fetchone()
    SV.log_changes(conn, "customers", opp["customer_id"], before, dict(after), reason=f"{VERSION}：使用可追溯 Prospect/官网证据补齐商机公司画像", actor="opportunity_worker")
    if opp.get("stage") == "new":
        OPS.update_opportunity(conn, opp["id"], {"stage":"researching"}, actor="opportunity_worker", reason=f"{VERSION}：公司背调完成")
    if not _complete(conn, task, worker_id=worker_id, reason=f"{VERSION}：公司画像已补齐"):
        return {"executed": False, "action": "opportunity_research_company", "reason": "task_changed"}
    return {"executed": True, "action": "opportunity_company_researched", "next": _materialize_next(conn, opp["id"]), "created_outbox": False}


def _usable_contact(conn, customer_id: str) -> dict | None:
    rows = [dict(r) for r in conn.execute(
        """SELECT * FROM contacts WHERE customer_id=? AND COALESCE(is_do_not_send,0)=0
           ORDER BY is_primary DESC,is_fallback DESC,id""", (customer_id,)
    ).fetchall()]
    bad = {"退信","无MX","语法非法","封禁"}
    for row in rows:
        if str(row.get("email") or "").strip() and str(row.get("verify_result") or "") not in bad:
            return row
    for row in rows:
        if str(row.get("whatsapp") or "").strip():
            return row
    return None


def _candidate_products(conn, candidate_id: str) -> list[str]:
    return [str(r[0]) for r in conn.execute(
        """SELECT DISTINCT p.code
           FROM prospect_product_matches m JOIN products p ON lower(p.code)=lower(m.product_code)
           WHERE m.candidate_id=? AND m.match_type<>'negative'
           ORDER BY m.match_score DESC,m.evidence_count DESC,p.code LIMIT 8""",
        (candidate_id,),
    ).fetchall()]


def execute_qualify(conn, task: dict, *, worker_id: str) -> dict:
    opp = OPS.get_opportunity(conn, task["opportunity_id"])
    customer_row = conn.execute("SELECT * FROM customers WHERE id=?", (opp["customer_id"],)).fetchone()
    customer = dict(customer_row) if customer_row else {}
    profile = str(customer.get("profile_md") or "").strip()
    if not profile:
        if opp.get("stage") != "researching":
            OPS.update_opportunity(conn, opp["id"], {"stage":"researching"}, actor="opportunity_worker", reason=f"{VERSION}：资格判断发现公司画像缺失，退回背调")
        if not _complete(conn, task, worker_id=worker_id, reason=f"{VERSION}：资格判断缺少公司画像，转 research_company"):
            return {"executed": False, "action": "opportunity_qualify", "reason": "task_changed"}
        return {"executed": True, "action": "opportunity_qualify_needs_company_research", "next": _materialize_next(conn, opp["id"]), "created_outbox": False}

    candidate = _source_candidate(conn, opp)
    if candidate and not (opp.get("product_codes") or []):
        products = _candidate_products(conn, candidate["id"])
        if products:
            opp = OPS.update_opportunity(
                conn, opp["id"], {"product_codes": products}, actor="opportunity_worker",
                reason=f"{VERSION}：使用 Prospect product matches 补齐商机产品范围",
            )

    contact = _usable_contact(conn, opp["customer_id"])
    if not contact:
        if not _complete(conn, task, worker_id=worker_id, reason=f"{VERSION}：资格判断缺少可用联系人，转 contact_research"):
            return {"executed": False, "action": "opportunity_qualify", "reason": "task_changed"}
        return {"executed": True, "action": "opportunity_qualify_needs_contact", "next": _materialize_next(conn, opp["id"]), "created_outbox": False}

    if not str(opp.get("source_candidate_id") or "").strip():
        return _gate_human(
            conn, task, worker_id=worker_id,
            reason=(
                f"{VERSION}：商机已有公司画像和联系人，但缺少 source_candidate_id；"
                "现有自动首触达 Provider 需要可追溯 Prospect 来源，禁止绕过来源门禁"
            ),
        )

    if opp.get("stage") != "ready_to_contact":
        opp = OPS.update_opportunity(
            conn, opp["id"], {"stage":"ready_to_contact"}, actor="opportunity_worker",
            reason=f"{VERSION}：公司画像与可用联系人齐备，进入待触达",
        )
    if not _complete(conn, task, worker_id=worker_id, reason=f"{VERSION}：资格收敛完成，进入 ready_to_contact"):
        return {"executed": False, "action": "opportunity_qualify", "reason": "task_changed"}
    return {"executed": True, "action": "opportunity_qualified_ready_to_contact", "next": _materialize_next(conn, opp["id"]), "created_outbox": False}


def _latest_opportunity_send(conn, opportunity_id: str) -> dict | None:
    rows: list[dict] = []
    for raw in conn.execute(
        """SELECT e.id outbox_id,'email' channel,e.sent_at sent_at,e.task_id
           FROM email_outbox e JOIN tasks t ON t.id=e.task_id
           WHERE t.opportunity_id=? AND e.status='sent' AND e.sent_at IS NOT NULL""",
        (opportunity_id,),
    ).fetchall():
        rows.append(dict(raw))
    for raw in conn.execute(
        """SELECT w.id outbox_id,'whatsapp' channel,w.executed_at sent_at,w.task_id
           FROM whatsapp_outbox w JOIN tasks t ON t.id=w.task_id
           WHERE t.opportunity_id=? AND w.status='sent' AND w.executed_at IS NOT NULL""",
        (opportunity_id,),
    ).fetchall():
        rows.append(dict(raw))
    rows = [x for x in rows if _dt(x.get("sent_at"))]
    rows.sort(key=lambda x: (_dt(x.get("sent_at")), str(x.get("outbox_id"))), reverse=True)
    return rows[0] if rows else None


def _source_task_send(conn, wait_task: dict, opportunity_id: str) -> dict | None:
    source_task_id = str(wait_task.get("source_task_id") or "").strip()
    if not source_task_id:
        # Reply-derived commercial sends can legitimately be taskless.  The sent
        # signal persists the authoritative outbox id in the wait-task note; use
        # that exact transport evidence before falling back to task-linked history.
        note = str(wait_task.get("note") or "")
        source_ref_id = next((
            line.split("=", 1)[1].strip()
            for line in note.splitlines()
            if line.startswith("source_ref_id=")
        ), "")
        source_channel = next((
            line.split("=", 1)[1].strip().lower()
            for line in note.splitlines()
            if line.startswith("source_channel=")
        ), "")
        if source_ref_id and source_channel == "email":
            row = conn.execute(
                """SELECT id outbox_id,'email' channel,sent_at,task_id
                   FROM email_outbox WHERE id=?
                     AND status IN ('sent','sent_archive_failed') AND sent_at IS NOT NULL""",
                (source_ref_id,),
            ).fetchone()
            if row:
                return dict(row)
        if source_ref_id and source_channel == "whatsapp":
            row = conn.execute(
                """SELECT id outbox_id,'whatsapp' channel,executed_at sent_at,task_id
                   FROM whatsapp_outbox WHERE id=? AND status='sent'
                     AND executed_at IS NOT NULL""",
                (source_ref_id,),
            ).fetchone()
            if row:
                return dict(row)
        return _latest_opportunity_send(conn, opportunity_id)
    rows: list[dict] = []
    email = conn.execute(
        """SELECT id outbox_id,'email' channel,sent_at,task_id
           FROM email_outbox WHERE task_id=? AND status IN ('sent','sent_archive_failed')
             AND sent_at IS NOT NULL ORDER BY sent_at DESC,id DESC LIMIT 1""",
        (source_task_id,),
    ).fetchone()
    if email:
        rows.append(dict(email))
    wa = conn.execute(
        """SELECT id outbox_id,'whatsapp' channel,executed_at sent_at,task_id
           FROM whatsapp_outbox WHERE task_id=? AND status='sent'
             AND executed_at IS NOT NULL ORDER BY executed_at DESC,id DESC LIMIT 1""",
        (source_task_id,),
    ).fetchone()
    if wa:
        rows.append(dict(wa))
    rows = [x for x in rows if _dt(x.get("sent_at"))]
    rows.sort(key=lambda x: (_dt(x.get("sent_at")), str(x.get("outbox_id"))), reverse=True)
    return rows[0] if rows else None


def _reply_after(conn, customer_id: str, sent_at: str) -> dict | None:
    row = conn.execute(
        """SELECT * FROM events WHERE customer_id=? AND direction='in' AND event_type='客户回复'
           AND COALESCE(occurred_at_bj,'')>? ORDER BY occurred_at_bj ASC,id ASC LIMIT 1""",
        (customer_id, sent_at),
    ).fetchone()
    return dict(row) if row else None


def _ensure_no_reply_followup(conn, opp: dict, source_task: dict, sent: dict) -> str:
    channel = str(sent.get("channel") or "email")
    action = f"商机无回复跟进：{opp.get('title') or opp['id']}"
    existing = conn.execute(
        """SELECT id FROM tasks WHERE opportunity_id=? AND status='open'
           AND task_type='opportunity_contact_followup' ORDER BY created_at,id LIMIT 1""",
        (opp["id"],),
    ).fetchone()
    if existing:
        return existing["id"]
    due = now_str()
    note = "\n".join([
        "【V3 Opportunity Contact Follow-up】",
        f"opportunity_id={opp['id']}",
        f"source_wait_task_id={source_task['id']}",
        f"source_outbox_id={sent.get('outbox_id') or ''}",
        f"source_channel={channel}",
        "已确认存在真实发送且等待期内无客户回复；只允许真实 Provider 生成待审批跟进，禁止自动发送。",
    ])
    return C.add_structured_task(
        conn, IdGen(conn, "tasks", "TSK"), opp["customer_id"],
        opportunity_id=opp["id"], action=action, due_date=due, kind="follow_up",
        priority="B", note=note, is_send=1, task_type="opportunity_contact_followup",
        trigger_type="opportunity_no_reply", trigger_at=due, max_attempts=3,
        requires_approval=True, auto_policy=("prepare_whatsapp" if channel == "whatsapp" else "prepare_email"),
        policy={
            "on_reply":"analyze_reply", "on_no_reply":"prepare_followup",
            "on_bounce":"disable_bounced_contact", "after_max_attempts":"low_frequency",
            "channel":channel, "allow_channel_switch":False, "requires_approval":True,
        },
        source_task_id=source_task["id"], next_worker_at=due,
    )


def _ensure_opportunity_reply_review(conn, opp: dict, reply: dict) -> dict:
    return IRTS.ensure_reply_review_task(
        conn,
        opp["customer_id"],
        reply_event_id=reply["id"],
        channel=reply.get("channel") or "email",
        subject=reply.get("subject"),
        body=reply.get("body"),
        reply_at_bj=reply.get("occurred_at_bj"),
        opportunity_id=opp["id"],
        actor="opportunity_worker",
    )


def _sent_opportunity_followup_count(conn, opportunity_id: str) -> int:
    return int(conn.execute(
        """SELECT COUNT(*) FROM tasks
           WHERE opportunity_id=? AND task_type='opportunity_contact_followup'
             AND status='done' AND sent_event_id IS NOT NULL""",
        (opportunity_id,),
    ).fetchone()[0])


def execute_wait_reply(conn, task: dict, *, worker_id: str) -> dict:
    opp = OPS.get_opportunity(conn, task["opportunity_id"])
    sent = _source_task_send(conn, task, opp["id"])
    if not sent:
        attempt = str(task.get("note") or "").count(_WAIT_SENT_RETRY_MARKER) + 1
        if attempt > 3:
            return _gate_human(
                conn, task, worker_id=worker_id,
                reason=f"{VERSION}：连续 3 次找不到该商机可靠真实发送证据；需要人工核对 transport linkage，禁止按无回复继续",
            )
        return _reschedule(conn, task, worker_id=worker_id, days=1, marker=_WAIT_SENT_RETRY_MARKER, reason="尚未找到该商机可靠真实发送证据")

    reply = _reply_after(conn, opp["customer_id"], str(sent["sent_at"]))
    if reply:
        if opp.get("stage") == "contacted":
            opp = OPS.update_opportunity(
                conn, opp["id"], {"stage":"engaged"}, actor="opportunity_worker",
                reason=f"{VERSION}：真实客户回复 {reply['id']} 晚于商机发送 {sent['outbox_id']}",
            )
        review = _ensure_opportunity_reply_review(conn, opp, reply)
        if not _complete(conn, task, worker_id=worker_id, reason=f"{VERSION}：检测到真实客户回复 {reply['id']}，结束等待并交给 reply-review"):
            return {"executed": False, "action": "opportunity_wait_reply", "reason": "task_changed"}
        return {
            "executed": True,
            "action": "opportunity_reply_received",
            "reply_event_id": reply["id"],
            "reply_review": review,
            "next": {"status": "reply_review_owns_next_action", "task_id": review.get("id")},
            "created_outbox": False,
        }

    if _sent_opportunity_followup_count(conn, opp["id"]) >= 3:
        if opp.get("stage") != "nurture":
            opp = OPS.update_opportunity(
                conn, opp["id"], {"stage":"nurture"}, actor="opportunity_worker",
                reason=f"{VERSION}：连续 3 次 Opportunity 无回复跟进均已真实发送且仍无回复，转低频培育",
            )
        if not _complete(conn, task, worker_id=worker_id, reason=f"{VERSION}：连续 3 次无回复跟进后停止主动追发，转 nurture"):
            return {"executed": False, "action": "opportunity_wait_reply", "reason": "task_changed"}
        return {
            "executed": True,
            "action": "opportunity_no_reply_moved_to_nurture",
            "next": _materialize_next(conn, opp["id"]),
            "created_outbox": False,
        }

    follow_id = _ensure_no_reply_followup(conn, opp, task, sent)
    if not _complete(conn, task, worker_id=worker_id, reason=f"{VERSION}：等待期内无客户回复，转审批门禁 follow-up {follow_id}"):
        return {"executed": False, "action": "opportunity_wait_reply", "reason": "task_changed"}
    return {"executed":True,"action":"opportunity_no_reply_followup_created","next_task_id":follow_id,"source_channel":sent["channel"],"created_outbox":False}


def execute_nurture_review(conn, task: dict, *, worker_id: str) -> dict:
    opp = OPS.get_opportunity(conn, task["opportunity_id"])
    created = str(task.get("created_at") or "")
    reply = conn.execute(
        """SELECT id,occurred_at_bj FROM events WHERE customer_id=? AND direction='in'
           AND event_type='客户回复' AND COALESCE(occurred_at_bj,'')>?
           ORDER BY occurred_at_bj ASC,id ASC LIMIT 1""",
        (opp["customer_id"], created),
    ).fetchone()
    if reply:
        opp = OPS.update_opportunity(
            conn, opp["id"], {"stage":"engaged"}, actor="opportunity_worker",
            reason=f"{VERSION}：nurture 期间收到真实客户回复 {reply['id']}，恢复 engaged",
        )
        if not _complete(conn, task, worker_id=worker_id, reason=f"{VERSION}：nurture 期间出现客户回复"):
            return {"executed":False,"action":"opportunity_nurture_review","reason":"task_changed"}
        return {"executed":True,"action":"opportunity_nurture_reactivated","next":_materialize_next(conn, opp["id"]),"created_outbox":False}
    return _reschedule(conn, task, worker_id=worker_id, days=30, marker="【Opportunity低频培育复核】", reason="暂无新的客户回复，继续低频培育")


def execute_research_dependency(conn, task: dict, *, worker_id: str) -> dict:
    """Advance an actual opportunity checkpoint without duplicating research.

    The specialist country/entity research remains independently scheduled.
    This opportunity-linked task preserves the commercial timeline and
    checks its source. Neither task authorizes an external message.
    """
    source_id=str(task.get("source_task_id") or "").strip()
    source=conn.execute(
        "SELECT * FROM tasks WHERE id=?",(source_id,)
    ).fetchone() if source_id else None
    if (not source or source["customer_id"]!=task["customer_id"]
            or source["task_type"] not in (
                "lanjing_existing_country_research",
                "lanjing_existing_entity_check",
                "opportunity_research_company")):
        return _gate_human(conn,task,worker_id=worker_id,
            reason=f"{VERSION}：商机主体核验依赖任务丢失或跨客户；需核实任务关联，禁止自动外发")

    if source["status"]=="open" and source["processing_state"] not in (
            "needs_human","paused","research_paused_no_new_evidence"):
        # Revisit once after the *owning* research worker's next deadline.
        # An overdue/claimed research task receives a short, bounded
        # follow-up rather than a busy-loop on every Orchestrator tick.
        now=datetime.datetime.now()
        next_due=max(now+datetime.timedelta(minutes=30),
                     _dt(source["next_worker_at"]) or
                     _dt(source["due_date"]) or now)
        due=next_due.strftime("%Y-%m-%d %H:%M:%S")
        before=dict(task)
        updated=conn.execute(
            """UPDATE tasks SET due_date=?,trigger_at=?,next_worker_at=?,
               processing_state='idle',worker_state='pending',
               claimed_by=NULL,claimed_at=NULL,lease_until=NULL,updated_at=?
               WHERE id=? AND status='open' AND claimed_by=?""",
            (due,due,due,now_str(),task["id"],worker_id)).rowcount
        if updated!=1:
            return {"executed":False,"action":"opportunity_dependency_wait_failed",
                    "reason":"task_changed"}
        after=dict(conn.execute(
            "SELECT * FROM tasks WHERE id=?",(task["id"],)).fetchone())
        SV.log_changes(conn,"tasks",task["id"],before,after,
            actor="opportunity_worker",
            reason=f"{VERSION}：按既有研究任务 {source_id} 的到期时间继续等待独立主体证据；不重复研究、不外发")
        # Once the 10:00 internal checkpoint actually runs, move the
        # opportunity's mirrored next-action date with its linked task.
        # Do not overwrite a newer date that another worker/user has set.
        current_opp=conn.execute(
            "SELECT * FROM sales_opportunities WHERE id=?",
            (task["opportunity_id"],)).fetchone()
        if (current_opp and current_opp["next_action_at"]
                and str(current_opp["next_action_at"])[:19] ==
                    str(before.get("due_date") or "")[:19]):
            old_opp=dict(current_opp)
            changed=conn.execute(
                """UPDATE sales_opportunities
                   SET next_action_at=?,updated_at=?
                   WHERE id=? AND next_action_at=?""",
                (due,now_str(),task["opportunity_id"],
                 current_opp["next_action_at"])).rowcount
            if changed:
                new_opp=dict(conn.execute(
                    "SELECT * FROM sales_opportunities WHERE id=?",
                    (task["opportunity_id"],)).fetchone())
                SV.log_changes(conn,"sales_opportunities",
                    task["opportunity_id"],old_opp,new_opp,
                    actor="opportunity_worker",
                    reason=f"{VERSION}：到期内部核查已执行，依赖研究 {source_id} "
                           "尚未完成，商机下一次检查与原研究到期时间同步")
        return {"executed":True,"action":"opportunity_dependency_deferred",
                "source_task_id":source_id,"next_worker_at":due,
                "created_outbox":False}

    # Existing research ended, exhausted its attempts, or is human-held.
    # If a separate, independently verified identity is not present the
    # commercial opportunity still requires explicit human resolution.
    next_action=OPS.next_best_action(conn,task["opportunity_id"],
                                   exclude_task_id=task["id"])
    if next_action.get("blocked"):
        return _gate_human(conn,task,worker_id=worker_id,
            reason=f"{VERSION}：关联主体研究 {source_id} 已无自动可执行工作，"
                   "企业主体或最终目的地尚未独立核实；请人工确认，禁止重发报价")
    if not _complete(conn,task,worker_id=worker_id,
                     reason=f"{VERSION}：关联研究 {source_id} 已解除商机身份阻塞"):
        return {"executed":False,"action":"opportunity_dependency_done_failed",
                "reason":"task_changed"}
    return {"executed":True,"action":"opportunity_dependency_resolved",
            "source_task_id":source_id,
            "next":_materialize_next(conn,task["opportunity_id"]),
            "created_outbox":False}


def execute(conn, task_id: str, *, worker_id: str, run_id: str | None = None) -> dict:
    task = _task(conn, task_id)
    if task.get("status") != "open" or task.get("claimed_by") != worker_id:
        return {"executed":False,"action":"opportunity_executor_not_claimed","reason":"task_not_claimed"}
    if not str(task.get("opportunity_id") or "").strip():
        return _gate_human(conn, task, worker_id=worker_id, reason=f"{VERSION}：Opportunity Task 缺少 opportunity_id")
    t = str(task.get("task_type") or "")
    if t == "opportunity_research_company":
        return execute_research_company(conn, task, worker_id=worker_id)
    if t == "opportunity_qualify":
        return execute_qualify(conn, task, worker_id=worker_id)
    if t == "opportunity_wait_reply":
        return execute_wait_reply(conn, task, worker_id=worker_id)
    if t == "opportunity_nurture_review":
        return execute_nurture_review(conn, task, worker_id=worker_id)
    if t == "opportunity_research_dependency":
        return execute_research_dependency(conn, task, worker_id=worker_id)
    return {"executed":False,"action":"opportunity_executor_unsupported","reason":t}
