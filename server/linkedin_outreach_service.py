"""Prepare research-grounded manual LinkedIn outreach tasks.

This service never sends LinkedIn messages. It only enriches a CRM task with a
verified profile URL, research basis, and Provider-generated copy so the human
work queue never asks the user to reconstruct missing execution context.
"""
from __future__ import annotations

import datetime
import re
from typing import Any

import crm_contact_research_service as CRS
import email_ai_provider as AIP
import email_ai_service as EAIS
import luoke_business_context as LBC
import services as SV
from db import IdGen, now_str
from importers import common as C

AI_MARKER = "【LinkedIn AI准备】"
RETRY_MARKER = "【LinkedIn AI准备待重试】"
CAREER_MARKER = "履历核验："
_URL_RE = re.compile(r"https?://[^\s<>\]\[()\"']+", re.I)
_SOURCE_RE = re.compile(r"AI文案来源=(Provider|Agent)[^\n]*", re.I)


def _urls(text: str | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in _URL_RE.findall(str(text or "")):
        url = raw.rstrip(".,;:，。；：）)")
        if url and url not in seen:
            seen.add(url)
            out.append(url)
    return out


def _linkedin_url(text: str | None) -> str | None:
    urls = [x for x in _urls(text) if "linkedin.com/" in x.lower()]
    if not urls:
        return None
    return next((x for x in urls if "/in/" in x.lower()), urls[0])


def task_note_ready(task_or_note: dict | str | None) -> bool:
    note = str(task_or_note.get("note") if isinstance(task_or_note, dict) else task_or_note or "")
    return bool(
        AI_MARKER in note
        and _SOURCE_RE.search(note)
        and re.search(r"(?:LinkedIn|领英)\s*[：:]\s*https?://[^\s]+linkedin\.com/", note, re.I)
        and re.search(r"背调依据\s*[：:]", note)
        and re.search(r"履历核验\s*[：:]\s*current\b", note, re.I)
        and re.search(r"连接邀请备注\s*[：:]\s*\S+", note, re.I | re.S)
        and re.search(r"通过后消息\s*[：:]\s*\S+", note, re.I | re.S)
    )


def _target_context(conn, task: dict, customer: dict) -> dict[str, Any]:
    action = str(task.get("action") or "")
    note = str(task.get("note") or "")
    contacts = [dict(x) for x in conn.execute(
        "SELECT * FROM contacts WHERE customer_id=? ORDER BY is_primary DESC,is_fallback DESC,id",
        (task["customer_id"],),
    ).fetchall()]

    link = _linkedin_url(note)
    target = None
    ranked = []
    for contact in contacts:
        c_link = _linkedin_url(contact.get("notes"))
        name = str(contact.get("name") or "").strip()
        score = 0
        if name and name.lower() in action.lower():
            score += 20
        for token in re.split(r"\s+", name):
            if len(token) >= 3 and token.lower() in action.lower():
                score += 3
        if c_link and link and c_link == link:
            score += 25
        if c_link and "/in/" in c_link.lower():
            score += 2
        ranked.append((score, contact, c_link))
    ranked.sort(key=lambda x: (-x[0], str(x[1].get("id") or "")))
    if ranked:
        target = ranked[0][1]
        if not link:
            link = ranked[0][2]

    if not link:
        link = _linkedin_url(customer.get("profile_md")) or _linkedin_url(customer.get("notes"))

    domain = str(customer.get("domain") or "").strip()
    website = domain if domain.startswith(("http://", "https://")) else (f"https://{domain}" if domain else None)
    if not website:
        for url in _urls(customer.get("profile_md")):
            if "linkedin.com/" not in url.lower():
                website = url
                break

    return {
        "linkedin_url": link,
        "website_url": website,
        "contact": target or {},
        "contacts": contacts,
    }


def _allowed_products_from_research(conn, text: str) -> list[dict[str, Any]]:
    allowed = []
    upper = str(text or "").upper()
    for product in LBC.allowed_products(conn):
        code = str(product.get("code") or "").strip()
        if not code:
            continue
        if re.search(rf"(?<![A-Z0-9]){re.escape(code.upper())}(?![A-Z0-9])", upper):
            allowed.append({
                "code": code,
                "name": product.get("name"),
                "category": product.get("category"),
                "aliases": product.get("aliases") or [],
            })
    return allowed[:8]


def _strip_signature(text: str) -> str:
    value = str(text or "").strip()
    for marker in ("\nBest regards", "\nKind regards", "\nRegards,", "\nSincerely,"):
        idx = value.lower().find(marker.lower())
        if idx >= 0:
            value = value[:idx].rstrip()
    return value


def _defer(conn, task: dict, reason: str, *, worker_id: str, run_id: str) -> dict:
    retry_at = (datetime.datetime.now() + datetime.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    raw_note = str(task.get("note") or "")
    old_note = raw_note.rstrip()
    line = f"{RETRY_MARKER}{now_str()}：{reason}；系统24小时后自动重试，不要求人工补文案。"
    new_note = (old_note + "\n" + line).strip()
    current_s = now_str()
    cur = conn.execute(
        """UPDATE tasks SET note=?,next_worker_at=?,processing_state='idle',
                  claimed_by=NULL,claimed_at=NULL,lease_until=NULL,last_run_id=?,
                  last_worker_at=?,updated_at=?
             WHERE id=? AND status=? AND action=? AND COALESCE(note,'')=?
               AND COALESCE(updated_at,'')=?""",
        (
            new_note, retry_at, run_id, current_s, current_s, task["id"],
            str(task.get("status") or ""), str(task.get("action") or ""),
            raw_note, str(task.get("updated_at") or ""),
        ),
    )
    if cur.rowcount != 1:
        return {
            "executed": False,
            "action": "linkedin_prep_changed_during_provider",
            "reason": "task_changed_during_provider",
        }
    SV.log_change(
        conn, "tasks", task["id"], "note", old_note, new_note,
        reason="LinkedIn人工待办资料未完整，系统自动准备/重试", actor="task_worker",
    )
    return {
        "executed": True,
        "action": "linkedin_prep_deferred",
        "ready": False,
        "reason": reason,
        "next_worker_at": retry_at,
        "approved": False,
        "scheduled": False,
        "sent": False,
    }


def _reroute_noncurrent_target(
    conn, task: dict, customer: dict, target: dict, *, employment_status: str,
    employment_basis: list[str], worker_id: str, run_id: str,
) -> dict:
    """Replace stale/non-current LinkedIn outreach with automatic contact research."""
    raw_note = str(task.get("note") or "")
    old_note = raw_note.rstrip()
    contact = target.get("contact") or {}
    contact_name = str(contact.get("name") or "该联系人").strip() or "该联系人"
    company = str(customer.get("name") or "该公司").strip() or "该公司"
    status_zh = {
        "retired": "已退休",
        "former": "已离职/不再任职",
        "uncertain": "当前任职无法确认",
    }.get(employment_status, "当前任职无法确认")
    basis_text = "；".join(employment_basis[:6]) if employment_basis else "缺少可验证的当前任职证据"
    audit = (
        f"【LinkedIn履历门禁】{now_str()}：{contact_name} {status_zh}；"
        f"依据：{basis_text}。停止把该人作为当前采购目标；先自动寻找现任 Procurement / Purchasing / Raw Materials / R&D 联系人。"
        + (" 若现任联系人持续找不到，可把此人仅作为一次转介备用。" if employment_status in {"retired", "former"} else "")
        + (f" 备用LinkedIn：{target.get('linkedin_url')}" if target.get("linkedin_url") else "")
    )
    current_s = now_str()
    cur = conn.execute(
        """UPDATE tasks SET status='done',done_at=?,processing_state='done',note=?,
                  claimed_by=NULL,claimed_at=NULL,lease_until=NULL,last_run_id=?,
                  last_worker_at=?,updated_at=?
             WHERE id=? AND status=? AND action=? AND COALESCE(note,'')=?
               AND COALESCE(updated_at,'')=?""",
        (
            current_s, (old_note + "\n" + audit).strip(), run_id, current_s, current_s,
            task["id"], str(task.get("status") or ""), str(task.get("action") or ""),
            raw_note, str(task.get("updated_at") or ""),
        ),
    )
    if cur.rowcount != 1:
        return {
            "executed": False,
            "action": "linkedin_career_gate_changed_during_provider",
            "reason": "task_changed_during_provider",
        }
    action = (
        f"寻找{company}现任原料采购/Procurement/Purchasing或R&D联系人；"
        f"原目标{contact_name}{status_zh}，仅保留转介备用"
    )
    due = current_s[:16]
    next_id = C.add_task(
        conn, IdGen(conn, "tasks", "TSK"), task["customer_id"],
        action=action, due_date=due,
    )
    if not next_id:
        raise RuntimeError("linkedin_career_gate_contact_research_task_not_created")
    next_note = (
        "【LinkedIn履历门禁转联系人研究】\n"
        f"来源待办：{task['id']}\n"
        f"原目标：{contact_name}\n"
        f"履历状态：{employment_status}\n"
        f"履历依据：{basis_text}\n"
        f"原LinkedIn：{target.get('linkedin_url') or '未记录'}\n"
        "先自动研究现任采购/原料采购/R&D联系人；只有确认当前任职与职责后，才允许重新生成LinkedIn人工待办。"
    )
    conn.execute(
        """UPDATE tasks SET kind='action',priority=COALESCE(priority,'A'),note=?,
                  processing_state='idle',next_worker_at=?,updated_at=?
             WHERE id=?""",
        (next_note, due, current_s, next_id),
    )
    SV.log_change(
        conn, "tasks", task["id"], "status", task.get("status"), "done",
        reason="LinkedIn履历核验发现目标非当前有效联系人，自动转现任联系人研究", actor="task_worker",
    )
    SV.log_change(
        conn, "tasks", next_id, "status", None, "open",
        reason="LinkedIn履历门禁：先找现任联系人，再决定人工触达策略", actor="task_worker",
    )
    return {
        "executed": True,
        "action": "linkedin_noncurrent_target_rerouted",
        "ready": False,
        "employment_status": employment_status,
        "employment_basis": employment_basis,
        "next_task_id": next_id,
        "referral_fallback": employment_status in {"retired", "former"},
        "approved": False,
        "scheduled": False,
        "sent": False,
    }


def prepare_task(conn, task_id: str, *, worker_id: str, run_id: str) -> dict:
    row = conn.execute(
        "SELECT t.*,c.name customer_name,c.country,c.customer_type,c.domain,c.profile_md,c.notes customer_notes "
        "FROM tasks t JOIN customers c ON c.id=t.customer_id WHERE t.id=?",
        (task_id,),
    ).fetchone()
    if not row:
        return {"executed": False, "action": "linkedin_prep", "reason": "task_not_found"}
    task = dict(row)
    customer = {
        "id": task["customer_id"], "name": task.get("customer_name"),
        "country": task.get("country"), "customer_type": task.get("customer_type"),
        "domain": task.get("domain"), "profile_md": task.get("profile_md"),
        "notes": task.get("customer_notes"),
    }
    target = _target_context(conn, task, customer)
    if not target.get("linkedin_url"):
        # Release any caller task-claim transaction before official-site crawling.
        conn.commit()
        try:
            CRS.research_customer_contacts(conn, task["customer_id"])
        except Exception:
            pass
        target = _target_context(conn, task, customer)
    if not target.get("linkedin_url"):
        return _defer(
            conn, task, "未找到可验证的个人 LinkedIn 主页；已自动执行联系人/官网研究",
            worker_id=worker_id, run_id=run_id,
        )

    contact = target.get("contact") or {}
    research_text = "\n".join([
        str(customer.get("profile_md") or "")[:7000],
        str(customer.get("notes") or "")[:2500],
        str(contact.get("notes") or "")[:3000],
        str(task.get("action") or ""),
        str(task.get("note") or "")[:5000],
    ])
    allowed_products = _allowed_products_from_research(conn, research_text)
    source_urls = []
    for text in (customer.get("profile_md"), customer.get("notes"), contact.get("notes"), task.get("note")):
        for url in _urls(text):
            if url not in source_urls:
                source_urls.append(url)
    context = {
        "task": {
            "id": task["id"],
            "objective": task.get("action"),
            "existing_note": str(task.get("note") or "")[:5000],
        },
        "customer": {
            "id": customer["id"], "name": customer.get("name"),
            "country": customer.get("country"), "customer_type": customer.get("customer_type"),
            "website": target.get("website_url"),
            "research_profile": str(customer.get("profile_md") or "")[:7000],
        },
        "contact": {
            "id": contact.get("id"), "name": contact.get("name"),
            "role": contact.get("role"), "role_class": contact.get("role_class"),
            "linkedin_url": target.get("linkedin_url"),
            "research_notes": str(contact.get("notes") or "")[:3000],
        },
        "research_sources": source_urls[:12],
        "recent_history": EAIS._recent_history(conn, task["customer_id"], None),
        "allowed_products": allowed_products,
        "luoke_business_context": LBC.provider_context(conn, technical=bool(allowed_products)),
        "constraints": [
            "Before outreach strategy, verify whether this person currently works for the target customer; old/historical job titles are not enough.",
            "This message will be sent manually on LinkedIn; never claim it has been sent.",
            "Use the supplied CRM background research and verified contact role as the personalization basis.",
            "If the contact role is not confirmed as purchasing, ask for role confirmation or referral.",
            "Do not invent customer needs, imports, projects, prices, samples, certifications, or exact product usage.",
            f"{LBC.COMPANY['short_name']} sources and supplies polymer additives from China, without claiming factory ownership or volunteering a trading-company label.",
            "Keep the LinkedIn message concise and practical; no signature is needed.",
        ],
    }
    status = AIP.provider_status()
    if not status.get("configured"):
        return _defer(conn, task, "AI Provider 未配置，无法生成基于背调的 LinkedIn 文案", worker_id=worker_id, run_id=run_id)

    # Never hold a SQLite read transaction across a slow Provider call. Other CRM
    # workers may write during the 30-180s model request; trying to upgrade the
    # stale read snapshot afterwards can raise SQLITE_BUSY_SNAPSHOT/database locked.
    # Release the snapshot first, then revalidate the task before writing output.
    conn.commit()
    try:
        result = AIP.generate_linkedin_outreach(context)
    except AIP.ProviderQuotaError:
        raise
    except Exception as exc:
        return _defer(
            conn, task, f"AI Provider 生成失败：{str(exc)[:300]}",
            worker_id=worker_id, run_id=run_id,
        )

    employment_status = str(result.get("contact_employment_status") or "uncertain").strip().lower()
    employment_basis = [
        str(x).strip() for x in result.get("contact_employment_basis") or []
        if str(x).strip()
    ]
    if employment_status not in {"current", "former", "retired", "uncertain"} or not employment_basis:
        employment_status = "uncertain"
    if employment_status in {"former", "retired"}:
        return _reroute_noncurrent_target(
            conn, task, customer, target,
            employment_status=employment_status,
            employment_basis=employment_basis,
            worker_id=worker_id, run_id=run_id,
        )

    message = _strip_signature(str(result.get("suggested_message") or ""))
    connection_note = _strip_signature(str(result.get("connection_note") or "")).replace("\n", " ").strip()
    confidence = float(result.get("confidence") or 0)
    advisories = [str(x).strip() for x in result.get("risk_flags") or [] if str(x).strip()]
    if employment_status == "uncertain":
        advisories.append("在职状态未完全核实，发送前请快速确认对方 LinkedIn 主页")
    if len(connection_note) > 200:
        advisories.append(f"LinkedIn connection note 超过200字符（{len(connection_note)}字），发送前请适当精简")
    if confidence < 0.65:
        advisories.append(f"LinkedIn 文案自评置信度较低：{confidence:.2f}（供人工审阅参考）")
    risk_flags: list[str] = []
    policy_catalog = (((context.get("luoke_business_context") or {}).get("product_policy") or {}).get("sellable_product_catalog") or [])
    risk_flags.extend(LBC.validate_customer_facing_text(
        message,
        task_allowed_products=allowed_products,
        sellable_products=policy_catalog,
    ))
    risk_flags.extend(LBC.validate_customer_facing_text(
        connection_note,
        task_allowed_products=allowed_products,
        sellable_products=policy_catalog,
    ))
    low = message.lower()
    if any(x in low for x in ("we manufacture", "we are a manufacturer", "our factory", "we produce")):
        risk_flags.append("LinkedIn 文案错误暗示洛可是生产厂家")
    if not message:
        risk_flags.append("Provider 未生成 LinkedIn message")
    if not connection_note:
        risk_flags.append("Provider 未生成 LinkedIn connection note")
    if risk_flags:
        return _defer(conn, task, "Provider 文案安全检查未通过：" + "；".join(dict.fromkeys(risk_flags))[:500], worker_id=worker_id, run_id=run_id)

    basis = [str(x).strip() for x in result.get("personalization_basis") or [] if str(x).strip()]
    if not basis:
        basis = ["CRM客户背调资料", "已核验联系人/LinkedIn资料"]
    model = status.get("effective_model") or status.get("model") or "configured-model"
    block = "\n".join([
        AI_MARKER,
        f"LinkedIn：{target['linkedin_url']}",
        *( [f"官网：{target['website_url']}"] if target.get("website_url") else [] ),
        f"AI文案来源=Provider/{model}；prompt={AIP.LINKEDIN_OUTREACH_PROMPT_VERSION}；confidence={confidence:.2f}",
        "背调依据：" + "；".join(basis[:6]),
        "履历核验：current；依据：" + "；".join(employment_basis[:6]),
        "执行方式：未连接时优先使用 Connect / 加为好友 + Add a note；不要点需要 InMail/Premium 的发消息入口。",
        "连接邀请备注：" + connection_note,
        "通过后消息：" + message,
        "安全边界：仅供人工 LinkedIn 执行；系统不会自动发送。若无法添加备注，可先仅发送连接邀请，接受后再发通过后消息。",
    ])
    raw_note = str(task.get("note") or "")
    old_note = raw_note.rstrip()
    new_note = (old_note + "\n" + block).strip()
    now = now_str()
    cur = conn.execute(
        """UPDATE tasks SET note=?,processing_state='needs_human',next_worker_at=NULL,
                  claimed_by=NULL,claimed_at=NULL,lease_until=NULL,last_run_id=?,
                  last_worker_at=?,updated_at=?
             WHERE id=? AND status=? AND action=? AND COALESCE(note,'')=?
               AND COALESCE(updated_at,'')=?""",
        (
            new_note, run_id, now, now, task["id"],
            str(task.get("status") or ""), str(task.get("action") or ""),
            raw_note, str(task.get("updated_at") or ""),
        ),
    )
    if cur.rowcount != 1:
        return {
            "executed": False,
            "action": "linkedin_prep_changed_during_provider",
            "reason": "task_changed_during_provider",
        }
    SV.log_change(
        conn, "tasks", task["id"], "note", old_note, new_note,
        reason="LinkedIn人工待办已由Provider基于CRM背调补齐执行资料", actor="task_worker",
    )
    return {
        "executed": True,
        "action": "linkedin_prep_ready",
        "ready": True,
        "linkedin_url": target.get("linkedin_url"),
        "website_url": target.get("website_url"),
        "message_source": f"Provider/{model}",
        "prompt_version": AIP.LINKEDIN_OUTREACH_PROMPT_VERSION,
        "confidence": confidence,
        "employment_status": employment_status,
        "connection_note": connection_note,
        "approved": False,
        "scheduled": False,
        "sent": False,
    }
