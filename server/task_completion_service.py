"""Shared task-completion workflow used by the web API and automated email results.

This is the single implementation for closing a send task, creating/reusing its outbound event,
updating touch/status fields, and deriving the next follow-up task from the existing task note.
Callers own the transaction and commit.
"""
from __future__ import annotations

import datetime
import os
import re
from typing import Optional

from db import IdGen, now_str
from importers import common as C
import search as S
import services as SV
import customer_cadence_service as CCS
import commercial_progress_projector as CPP
import taxonomy as TAX


def _project_commercial_safe(conn, *, event_id: str | None = None, task_id: str | None = None):
    conn.execute("SAVEPOINT commercial_progress_projection")
    try:
        out = {}
        if event_id:
            out["event"] = CPP.project_event(conn, event_id, actor="task_completion_projector")
        if task_id:
            out["task"] = CPP.project_task(conn, task_id, actor="task_completion_projector")
        conn.execute("RELEASE SAVEPOINT commercial_progress_projection")
        return out
    except Exception as exc:
        conn.execute("ROLLBACK TO SAVEPOINT commercial_progress_projection")
        conn.execute("RELEASE SAVEPOINT commercial_progress_projection")
        return {"ok": False, "error": str(exc)}


class TaskCompletionError(RuntimeError):
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


def _touch(conn, cid: str, when: Optional[str], status: Optional[str], *, actor: str) -> None:
    row = conn.execute(
        "SELECT status,first_touch_at,last_touch_at FROM customers WHERE id=?", (cid,)
    ).fetchone()
    if not row:
        raise TaskCompletionError(404, "customer not found")
    w = when or now_str()
    first = row["first_touch_at"] or w
    last = max([x for x in (row["last_touch_at"], w) if x])
    if status:
        conn.execute(
            "UPDATE customers SET status=?,first_touch_at=?,last_touch_at=?,updated_at=? WHERE id=?",
            (status, first, last, now_str(), cid),
        )
        if row["status"] != status:
            SV.log_change(
                conn, "customers", cid, "status", row["status"], status,
                reason="发送完成时同步状态", actor=actor,
            )
    else:
        conn.execute(
            "UPDATE customers SET first_touch_at=?,last_touch_at=?,updated_at=? WHERE id=?",
            (first, last, now_str(), cid),
        )


def _dt(s: Optional[str]) -> Optional[datetime.datetime]:
    if not s:
        return None
    try:
        return datetime.datetime.fromisoformat(str(s)[:16])
    except ValueError:
        return None


_META_HEADER_RE = re.compile(
    r"^[·\-*•#]?\s*[【\[]?\s*(无回复后续分支|后续分支|触发条件|未回复分支)\s*[】\]]?\s*[:：]?\s*$"
)
_META_FIELD_RE = re.compile(
    r"^[·\-*•#]?\s*[【\[]?\s*(下一节点|下一动作|时间|渠道|对象)\s*[】\]]?\s*[:：]"
)
_ACTION_LINE_RES = (
    re.compile(r"^[·\-*•#]?\s*(?:动作|下一步|跟进内容|内容)\s*[:：]\s*(.+)$"),
    re.compile(r"^[·\-*•#]?\s*【\s*(?:动作|下一步|跟进内容|内容)\s*】\s*[:：]?\s*(.+)$"),
)
_LOW_FREQUENCY_DAYS = max(
    7, int(os.getenv("CRM_TASK_WORK_LOW_FREQUENCY_DEFAULT_DAYS", "30"))
)
_EXPLICIT_LOW_FREQUENCY_POLICY_RE = re.compile(
    r"(?:再无|仍无|若无|如无)(?:回复|回应).{0,48}"
    r"(?:降低频率|低频|暂停定期跟进|不再自动创建高频跟进|不再主动联系|安静等待)",
    re.I,
)


def _is_meta_line(line: str) -> bool:
    s = (line or "").strip()
    return bool(_META_HEADER_RE.match(s) or _META_FIELD_RE.match(s))


def _derive_action_tail(snippet: str, due: str) -> str:
    snippet = snippet or ""
    pools = []
    idx = snippet.find(due)
    if idx >= 0:
        after = snippet[idx + len(due):]
        nl = after.find("\n")
        after = after[nl + 1:] if nl >= 0 else ""
        if after.strip():
            pools.append([ln.strip() for ln in after.splitlines() if ln.strip()])
    pools.append([ln.strip() for ln in snippet.splitlines() if ln.strip()])

    tail = ""
    for pool in pools:
        for ln in pool:
            for rx in _ACTION_LINE_RES:
                m = rx.match(ln)
                if m:
                    tail = m.group(1)
                    break
            if tail:
                break
        if tail:
            break
    if not tail:
        for pool in pools:
            for ln in pool:
                if not _is_meta_line(ln):
                    tail = ln
                    break
            if tail:
                break
    if not tail:
        return "按原计划进行下一次跟进"

    tail = re.sub(r"\s+", " ", tail).strip()
    tail = re.sub(
        r"^[【\[]?\s*(无回复后续分支|后续分支|触发条件|未回复分支)\s*[】\]]?\s*[:：]?\s*",
        "", tail,
    )
    tail = re.sub(r"^若无?回复[，,、]?\s*", "", tail)
    tail = re.sub(
        r"^20\d{2}-\d{2}-\d{2}\s+\d{2}:\d{2}\s*(?:北京时间|北京)?\s*[，,、。:：]?\s*",
        "", tail,
    )
    tail = re.sub(
        r"^若\s*20\d{2}-\d{2}-\d{2}\s+\d{2}:\d{2}[^，,。]{0,24}[，,、]\s*",
        "", tail,
    )
    tail = tail.lstrip("【】[]（）()：:；;，,。·-*# \t")
    tail = tail.rstrip(" \t：:；;，,。·-*#")
    if not tail:
        return "按原计划进行下一次跟进"
    if len(tail) > 140:
        tail = tail[:137].rstrip() + "…"
    return tail


def _has_real_reply_after(conn, customer_id: str, anchor: Optional[str]) -> Optional[str]:
    """Return the first reliable real reply after anchor; auto-replies are not 客户回复 events."""
    if not _dt(anchor):
        return None
    row = conn.execute(
        """SELECT id FROM events
           WHERE customer_id=? AND direction='in' AND event_type='客户回复'
             AND COALESCE(occurred_at_bj,'')>?
           ORDER BY occurred_at_bj ASC,id ASC LIMIT 1""",
        (customer_id, anchor),
    ).fetchone()
    return row['id'] if row else None


def _auto_low_frequency_review_from_policy(
    conn,
    *,
    customer_id: str,
    source_task,
    source_event_id: Optional[str],
    base: datetime.datetime,
    actor: str,
) -> Optional[str]:
    policy_text = "\n".join([
        str(source_task["action"] or ""),
        str(source_task["note"] or ""),
    ])
    if not _EXPLICIT_LOW_FREQUENCY_POLICY_RE.search(policy_text):
        return None

    due = (base + datetime.timedelta(days=_LOW_FREQUENCY_DAYS)).strftime("%Y-%m-%d %H:%M")
    action = (
        "低频复核：仅检查最后一次跟进后是否有真实回复、新采购/项目证据或新联系人；"
        "无新增价值则继续安静等待"
    )
    note = (
        "【系统自动生成】上一条发送待办明确写明“再无回复/回应则降低频率或暂停高频跟进”。\n"
        f"来源待办：{source_task['id']}\n"
        f"来源事件：{source_event_id or '未生成事件'}\n"
        f"低频周期：{_LOW_FREQUENCY_DAYS}天。\n"
        "本待办 is_send=0，只做低频复核，不创建高频外发。"
    )
    tid = C.add_structured_task(
        conn, IdGen(conn, "tasks", "TSK"), customer_id,
        action=action, due_date=due, event_id=source_event_id,
        kind="waiting", priority="C", note=note, is_send=0,
        task_type="low_frequency_review", trigger_type="due_at",
        trigger_at=due, requires_approval=False, auto_policy="low_frequency",
        policy={
            "on_reply": "analyze_reply",
            "after_max_attempts": "low_frequency",
            "channel": "any",
            "allow_channel_switch": False,
            "requires_approval": False,
        },
        source_task_id=source_task["id"], source_event_id=source_event_id,
        next_worker_at=due,
    )
    if not tid:
        return None
    SV.log_change(
        conn, "tasks", tid, "status", None, "open",
        reason="发送完成后根据显式降频策略生成低频复核待办", actor=actor,
    )
    return tid


def _auto_next_task_from_note(conn, *, customer_id: str, source_task,
                              source_event_id: Optional[str],
                              base_time: Optional[str], actor: str) -> Optional[str]:
    note = source_task["note"] or ""
    exists = conn.execute(
        "SELECT id FROM tasks WHERE customer_id=? AND status='open' LIMIT 1",
        (customer_id,),
    ).fetchone()
    if exists:
        return None

    base = _dt(base_time) or datetime.datetime.now()
    # This helper only creates a no-reply branch. If a reliable real customer reply already
    # happened after the source send, do not resurrect the stale branch even if the caller
    # completes/replays the source task later.
    reply_event_id = _has_real_reply_after(conn, customer_id, base_time)
    if reply_event_id:
        return None
    if not note:
        low = _auto_low_frequency_review_from_policy(
            conn,
            customer_id=customer_id,
            source_task=source_task,
            source_event_id=source_event_id,
            base=base,
            actor=actor,
        )
        if low:
            return low
        cadence = CCS.ensure_customer_task(
            conn, customer_id, as_of=base, actor=actor,
            source_task_id=source_task["id"],
        )
        return cadence.get("task_id") if cadence.get("created") else None
    branch_pos = max(note.rfind("后续分支"), note.rfind("触发条件"), note.rfind("未回复分支"))
    search_start = branch_pos if branch_pos >= 0 else 0
    candidates = []
    for m in re.finditer(r"(20\d{2}-\d{2}-\d{2})\s+(\d{2}:\d{2})", note[search_start:]):
        due = f"{m.group(1)} {m.group(2)}"
        d = _dt(due)
        if d and d > base + datetime.timedelta(minutes=1):
            candidates.append((search_start + m.start(), due))
    if not candidates:
        low = _auto_low_frequency_review_from_policy(
            conn,
            customer_id=customer_id,
            source_task=source_task,
            source_event_id=source_event_id,
            base=base,
            actor=actor,
        )
        if low:
            return low
        cadence = CCS.ensure_customer_task(
            conn, customer_id, as_of=base, actor=actor,
            source_task_id=source_task["id"],
        )
        return cadence.get("task_id") if cadence.get("created") else None
    pos, due = candidates[0]

    prefix_pos = max(
        note.rfind("后续分支", 0, pos),
        note.rfind("触发条件", 0, pos),
        note.rfind("若", 0, pos),
    )
    if prefix_pos < 0:
        prefix_pos = max(0, pos - 80)
    snippet = note[prefix_pos:].strip()
    if len(snippet) > 1400:
        snippet = snippet[:1400].rstrip() + "…"

    action_tail = _derive_action_tail(snippet, due)
    action = f"若无回复，{due} 后续跟进：{action_tail}"
    if len(action) > 180:
        action = action[:177].rstrip() + "…"

    is_send = 1 if re.search(r"(邮件|email|WhatsApp|WA|发送|发信|转介)", snippet, re.I) else 0
    next_note = (
        "【系统自动生成】本待办由上一条发送待办完成后，根据其备注中的后续分支创建。\n"
        f"来源待办：{source_task['id']}\n"
        f"来源事件：{source_event_id or '未生成事件'}\n"
        "本待办完成时会继续按下方分支里的下一个绝对时间链式生成。\n\n"
        f"{snippet}"
    )
    next_kind = "follow_up" if is_send else "waiting"
    rule_channel = (
        "whatsapp" if re.search(r"(WhatsApp|\bWA\b)", snippet, re.I)
        else "email" if re.search(r"(邮件|email|发信)", snippet, re.I)
        else "any"
    )
    rule_action = "prepare_followup" if is_send else "human_review"
    tid = C.add_structured_task(
        conn, IdGen(conn, "tasks", "TSK"), customer_id,
        action=action, due_date=due, event_id=source_event_id,
        kind=next_kind, priority=source_task["priority"], note=next_note,
        is_send=is_send,
        task_type="no_reply_followup" if is_send else "internal_review",
        trigger_type="no_reply_at", trigger_at=due, max_attempts=2,
        requires_approval=bool(is_send), auto_policy=rule_action,
        policy={
            "on_reply": "analyze_reply",
            "on_no_reply": rule_action,
            "on_bounce": "disable_bounced_contact",
            "after_max_attempts": "low_frequency",
            "channel": rule_channel,
            "allow_channel_switch": False,
            "requires_approval": bool(is_send),
        },
        source_task_id=source_task["id"], source_event_id=source_event_id,
        next_worker_at=due,
    )
    if not tid:
        return None
    SV.log_change(
        conn, "tasks", tid, "status", None, "open",
        reason="发送完成后自动生成下一步待办", actor=actor,
    )
    return tid


def _task_note_value(note: str | None, label: str) -> str | None:
    text = str(note or "")
    matches = list(re.finditer(rf"{re.escape(label)}\s*[：:]\s*", text, flags=re.I))
    if not matches:
        return None
    body = text[matches[-1].end():].strip()
    stop = re.search(
        r"\n\s*(?:连接邀请备注|通过后消息|建议消息|完整消息|执行方式|安全边界|边界|【|下一节点|动作)\s*[：:]?",
        body,
        flags=re.I,
    )
    if stop:
        body = body[:stop.start()].strip()
    return body or None


def _auto_linkedin_connection_check(
    conn,
    *,
    customer_id: str,
    source_task,
    source_event_id: Optional[str],
    base_time: Optional[str],
    contact_id: Optional[str],
    actor: str,
) -> Optional[str]:
    exists = conn.execute(
        "SELECT id FROM tasks WHERE customer_id=? AND status='open' LIMIT 1",
        (customer_id,),
    ).fetchone()
    if exists:
        return None
    customer = conn.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone()
    if not customer:
        return None
    due_dt = CCS._bj_workday_target(dict(customer), base_time or now_str(), 5)
    due = due_dt.strftime("%Y-%m-%d %H:%M")
    contact = None
    if contact_id:
        contact = conn.execute(
            "SELECT name,notes FROM contacts WHERE id=? AND customer_id=?",
            (contact_id, customer_id),
        ).fetchone()
    contact_name = str(contact["name"] if contact else "LinkedIn联系人").strip() or "LinkedIn联系人"
    source_note = str(source_task["note"] or "")
    linkedin_url = None
    m = re.search(r"https?://[^\s<>]+linkedin\.com/[^\s<>]+", source_note, flags=re.I)
    if m:
        linkedin_url = m.group(0).rstrip(".,;:，。；：）)")
    connection_note = _task_note_value(source_note, "连接邀请备注")
    post_accept = _task_note_value(source_note, "通过后消息") or _task_note_value(source_note, "建议消息")
    action = (
        f"检查{contact_name}的LinkedIn连接状态；"
        "若已接受，按卡片中的通过后消息执行；若未接受，继续等待且不重复邀请"
    )
    note = "\n".join([
        "【LinkedIn连接邀请等待】",
        f"来源待办：{source_task['id']}",
        f"来源事件：{source_event_id or '未生成事件'}",
        f"联系人：{contact_name}",
        *( [f"LinkedIn：{linkedin_url}"] if linkedin_url else [] ),
        "当前状态：已发送连接邀请，等待对方接受。",
        "规则：不要重复发送连接邀请；接受后再发送通过后消息。",
        *( [f"连接邀请备注：{connection_note}"] if connection_note else [] ),
        *( [f"通过后消息：{post_accept}"] if post_accept else [] ),
        "安全边界：此节点只在到期时需要人工检查LinkedIn连接状态；系统不会自动在LinkedIn发送任何内容。",
    ])
    tid = C.add_structured_task(
        conn, IdGen(conn, "tasks", "TSK"), customer_id,
        action=action, due_date=due, event_id=source_event_id,
        kind="waiting", priority=source_task["priority"], note=note,
        is_send=1, task_type="human_review", trigger_type="due_at",
        trigger_at=due, max_attempts=1, requires_approval=False,
        auto_policy="human_review",
        policy={
            "after_max_attempts": "low_frequency",
            "channel": "linkedin",
            "allow_channel_switch": False,
            "requires_approval": False,
        },
        source_task_id=source_task["id"], source_event_id=source_event_id,
        next_worker_at=due,
    )
    if tid:
        SV.log_change(
            conn, "tasks", tid, "status", None, "open",
            reason="LinkedIn连接邀请已人工发出；自动创建接受状态复核节点", actor=actor,
        )
    return tid


MANUAL_RESULT_SPECS = {
    "linkedin_connection_request_sent": {
        "channel": "linkedin", "event_type": "跟进", "event": True, "touch": True,
        "outcome": "已发送LinkedIn连接邀请；等待对方接受后再发送通过后消息",
        "source": "LinkedIn人工执行登记", "next": "linkedin_check",
    },
    "linkedin_message_sent": {
        "channel": "linkedin", "event_type": "跟进", "event": True, "touch": True,
        "outcome": "LinkedIn已连接并已发送通过后消息",
        "source": "LinkedIn人工执行登记", "next": "normal_followup",
    },
    "linkedin_connection_not_accepted": {
        "channel": "linkedin", "event_type": "状态变更", "event": False, "touch": False,
        "outcome": "LinkedIn连接邀请尚未接受；不重复邀请，转低频复核",
        "source": "LinkedIn人工状态核验", "next": "low_frequency_30",
    },
    "linkedin_unable_to_contact": {
        "channel": "linkedin", "event_type": "状态变更", "event": False, "touch": False,
        "outcome": "LinkedIn当前无法完成有效联系；停止重复动作并转低频复核",
        "source": "LinkedIn人工状态核验", "next": "low_frequency_30",
    },
    "phone_reached_right_person": {
        "channel": "phone", "event_type": "跟进", "event": True, "touch": True,
        "outcome": "电话已接通目标/相关联系人",
        "source": "电话人工执行登记", "next": "low_frequency_7",
    },
    "phone_referral_received": {
        "channel": "phone", "event_type": "转介", "event": True, "touch": True,
        "outcome": "电话获得新联系人/部门转介；待系统核验并接棒",
        "source": "电话人工执行登记", "next": "contact_research",
        "require_note": True,
    },
    "phone_no_answer": {
        "channel": "phone", "event_type": "其他", "event": True, "touch": False,
        "outcome": "电话未接通；不连续拨打，转低频复核",
        "source": "电话人工执行登记", "next": "low_frequency_14",
    },
    "phone_explicit_rejection": {
        "channel": "phone", "event_type": "其他", "event": True, "touch": True,
        "outcome": "电话中明确拒绝供应商开发/后续联系；停止主动开发",
        "source": "电话人工执行登记", "next": "none", "customer_status": "不再开发",
    },
    "phone_invalid_number": {
        "channel": "phone", "event_type": "其他", "event": True, "touch": False,
        "outcome": "电话核验为无效号码；保留历史号码证据并重新研究有效渠道",
        "source": "电话人工执行登记", "next": "contact_research", "mark_phone_invalid": True,
    },
    "web_form_submitted": {
        "channel": "web_form", "event_type": "跟进", "event": True, "touch": True,
        "outcome": "官网联系表单已人工提交成功",
        "source": "官网表单人工执行登记", "next": "normal_followup",
    },
    "web_form_unavailable": {
        "channel": "web_form", "event_type": "状态变更", "event": False, "touch": False,
        "outcome": "官网联系表单不可用；重新研究其他有效渠道",
        "source": "官网表单人工执行登记", "next": "contact_research",
    },
    "web_form_failed": {
        "channel": "web_form", "event_type": "状态变更", "event": False, "touch": False,
        "outcome": "官网联系表单提交失败/验证失败；重新研究其他有效渠道",
        "source": "官网表单人工执行登记", "next": "contact_research",
    },
}


def _manual_result_note(base: str, note: Optional[str]) -> str:
    clean = str(note or "").strip()
    return base if not clean else f"{base}；记录：{clean}"


def _mark_task_done(conn, task, *, event_id: Optional[str], actor: str, reason: str) -> None:
    done = now_str()
    sets = [
        "status='done'", "done_at=?", "updated_at=?", "processing_state='done'",
        "claimed_by=NULL", "claimed_at=NULL", "lease_until=NULL",
    ]
    vals: list[object] = [done, done]
    if event_id:
        sets.append("sent_event_id=?")
        vals.append(event_id)
    vals.append(task["id"])
    conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id=?", vals)
    if task["status"] != "done":
        SV.log_change(
            conn, "tasks", task["id"], "status", task["status"], "done",
            reason=reason, actor=actor,
        )
    if event_id and event_id != task["sent_event_id"]:
        SV.log_change(
            conn, "tasks", task["id"], "sent_event_id", task["sent_event_id"], event_id,
            reason="人工外部动作登记事件", actor=actor,
        )


def _append_contact_note(conn, contact_id: Optional[str], customer_id: str, text: str, *, actor: str) -> None:
    if not contact_id:
        return
    row = conn.execute(
        "SELECT notes FROM contacts WHERE id=? AND customer_id=?", (contact_id, customer_id)
    ).fetchone()
    if not row:
        return
    old = str(row["notes"] or "").strip()
    if text in old:
        return
    new = (old + "\n" + text).strip() if old else text
    conn.execute("UPDATE contacts SET notes=? WHERE id=?", (new, contact_id))
    SV.log_change(
        conn, "contacts", contact_id, "notes", old or None, new,
        reason="人工渠道执行结果回写联系人证据", actor=actor,
    )


def _manual_contact_research_task(
    conn, *, customer_id: str, source_task, source_event_id: Optional[str],
    result_note: Optional[str], reason: str, actor: str,
) -> Optional[str]:
    existing = conn.execute(
        """SELECT id FROM tasks WHERE customer_id=? AND status='open'
           AND task_type='contact_research' ORDER BY created_at LIMIT 1""",
        (customer_id,),
    ).fetchone()
    if existing:
        return existing["id"]
    due = now_str()[:16]
    note = "\n".join([
        "【人工渠道结果自动接棒】",
        f"来源待办：{source_task['id']}",
        f"来源事件：{source_event_id or '无外发事件'}",
        f"触发原因：{reason}",
        *([f"人工记录：{str(result_note).strip()}"] if str(result_note or "").strip() else []),
        "由 Agent 自动核验官网、联系人、Email/WhatsApp/LinkedIn 等可验证渠道；本任务不发送消息。",
    ])
    tid = C.add_structured_task(
        conn, IdGen(conn, "tasks", "TSK"), customer_id,
        action="根据人工渠道结果核验新联系人/有效替代渠道并继续推进",
        due_date=due, event_id=source_event_id,
        kind="action", priority=source_task["priority"], note=note, is_send=0,
        task_type="contact_research", trigger_type="due_at", trigger_at=due,
        max_attempts=3, requires_approval=False, auto_policy="research_contact",
        policy={
            "on_no_contact": "retry_contact",
            "after_max_attempts": "low_frequency",
            "channel": "any", "allow_channel_switch": False,
            "requires_approval": False,
        },
        source_task_id=source_task["id"], source_event_id=source_event_id,
        next_worker_at=due,
    )
    if tid:
        SV.log_change(
            conn, "tasks", tid, "status", None, "open",
            reason="人工渠道结果后自动创建联系人/渠道研究待办", actor=actor,
        )
    return tid


def _manual_low_frequency_task(
    conn, *, customer_id: str, source_task, source_event_id: Optional[str],
    base_time: Optional[str], days: int, reason: str, actor: str,
) -> Optional[str]:
    if conn.execute(
        "SELECT id FROM tasks WHERE customer_id=? AND status='open' LIMIT 1", (customer_id,)
    ).fetchone():
        return None
    base = _dt(base_time) or datetime.datetime.now()
    due = (base + datetime.timedelta(days=max(7, int(days)))).strftime("%Y-%m-%d %H:%M")
    note = "\n".join([
        "【人工渠道结果自动低频】",
        f"来源待办：{source_task['id']}",
        f"来源事件：{source_event_id or '无外发事件'}",
        f"原因：{reason}",
        "仅检查是否出现新回复、新联系人、新采购/项目证据；无新增价值则继续等待，不自动外发。",
    ])
    tid = C.add_structured_task(
        conn, IdGen(conn, "tasks", "TSK"), customer_id,
        action="低频复核人工渠道结果；仅有新增业务证据时再推进",
        due_date=due, event_id=source_event_id,
        kind="waiting", priority="C", note=note, is_send=0,
        task_type="low_frequency_review", trigger_type="due_at", trigger_at=due,
        max_attempts=1, requires_approval=False, auto_policy="low_frequency",
        policy={
            "on_reply": "analyze_reply", "after_max_attempts": "low_frequency",
            "channel": "any", "allow_channel_switch": False,
            "requires_approval": False,
        },
        source_task_id=source_task["id"], source_event_id=source_event_id,
        next_worker_at=due,
    )
    if tid:
        SV.log_change(
            conn, "tasks", tid, "status", None, "open",
            reason="人工渠道结果后自动创建低频复核待办", actor=actor,
        )
    return tid


def complete_manual_task(
    conn,
    tid: str,
    *,
    manual_result: str,
    occurred_at: Optional[str] = None,
    contact_id: Optional[str] = None,
    result_note: Optional[str] = None,
    body: Optional[str] = None,
    actor: str = "web",
) -> dict:
    """Close a manual external action from a structured factual result.

    This never approves, schedules or sends Email/WhatsApp. Failed/unavailable
    manual actions are recorded without pretending an outbound message was sent.
    """
    result = str(manual_result or "").strip().lower()
    spec = MANUAL_RESULT_SPECS.get(result)
    if not spec:
        raise TaskCompletionError(
            400, "manual_result 不支持；请使用 LinkedIn/电话/官网表单的结构化执行结果"
        )
    t = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    if not t:
        raise TaskCompletionError(404, "task not found")
    if t["status"] != "open":
        raise TaskCompletionError(409, "task is not open")
    cid = t["customer_id"]
    clean_note = str(result_note or "").strip()
    if spec.get("require_note") and not clean_note:
        raise TaskCompletionError(400, "该结果必须填写实际转介联系人/部门信息")
    if contact_id and not conn.execute(
        "SELECT 1 FROM contacts WHERE id=? AND customer_id=?", (contact_id, cid)
    ).fetchone():
        raise TaskCompletionError(400, "contact_id 不属于当前客户")

    when = occurred_at or now_str()
    outcome = _manual_result_note(str(spec["outcome"]), clean_note)
    eid = None
    if spec.get("event"):
        eid = C.add_event(
            conn, IdGen(conn, "events", "EVT"), cid,
            channel=str(spec["channel"]), direction="out",
            event_type=str(spec["event_type"]), occurred_at_bj=when,
            subject=t["action"] or None,
            body=(body or clean_note or t["note"] or None),
            contact_id=contact_id, source=str(spec["source"]), outcome=outcome,
        )
        if eid:
            S.index_events(conn, [eid])
            if spec.get("touch"):
                _touch(conn, cid, when, spec.get("customer_status"), actor=actor)
    elif spec.get("customer_status"):
        _touch(conn, cid, when, str(spec["customer_status"]), actor=actor)

    if spec.get("mark_phone_invalid") and contact_id:
        _append_contact_note(
            conn, contact_id, cid,
            f"【电话核验】{when[:16]}：该号码人工拨打确认无效，禁止继续使用该号码作为电话触达依据。",
            actor=actor,
        )

    audit = f"【人工渠道结构化结果】{when[:16]} · {result} · {outcome}"
    old_note = str(t["note"] or "").rstrip()
    if audit not in old_note:
        new_note = (old_note + "\n" + audit).strip() if old_note else audit
        conn.execute("UPDATE tasks SET note=? WHERE id=?", (new_note, tid))
        SV.log_change(
            conn, "tasks", tid, "note", old_note or None, new_note,
            reason="记录人工渠道结构化执行结果", actor=actor,
        )
        t = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()

    _mark_task_done(
        conn, t, event_id=eid, actor=actor, reason="人工渠道结构化结果完成待办"
    )
    t_after = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    next_tid = None
    referral_handoff = None
    next_kind = str(spec.get("next") or "none")
    if result == "phone_referral_received":
        # Reuse the same referral pipeline as Email/WhatsApp, but only after the
        # user has recorded the actual phone-call facts. A same-domain MX-valid
        # email can become referral_followup; ambiguous evidence stays research-only.
        import referral_workflow_service as RFS
        referral_handoff = RFS.process_manual_phone_referral(
            conn,
            customer_id=cid,
            source_event_id=eid or "",
            result_note=clean_note,
            source_contact_id=contact_id,
        )
        next_tid = referral_handoff.get("task_id")
        if not next_tid:
            next_tid = _manual_contact_research_task(
                conn, customer_id=cid, source_task=t_after, source_event_id=eid,
                result_note=clean_note, reason=outcome, actor=actor,
            )
    elif next_kind == "linkedin_check":
        next_tid = _auto_linkedin_connection_check(
            conn, customer_id=cid, source_task=t_after, source_event_id=eid,
            base_time=when, contact_id=contact_id, actor=actor,
        )
    elif next_kind == "normal_followup":
        next_tid = _auto_next_task_from_note(
            conn, customer_id=cid, source_task=t_after,
            source_event_id=eid, base_time=when, actor=actor,
        )
    elif next_kind == "contact_research":
        next_tid = _manual_contact_research_task(
            conn, customer_id=cid, source_task=t_after, source_event_id=eid,
            result_note=clean_note, reason=outcome, actor=actor,
        )
    elif next_kind.startswith("low_frequency_"):
        days = int(next_kind.rsplit("_", 1)[-1])
        next_tid = _manual_low_frequency_task(
            conn, customer_id=cid, source_task=t_after, source_event_id=eid,
            base_time=when, days=days, reason=outcome, actor=actor,
        )

    commercial_projection = _project_commercial_safe(
        conn, event_id=eid, task_id=tid
    )
    return {
        "task_id": tid, "event_id": eid, "next_task_id": next_tid,
        "manual_result": result, "channel": spec["channel"],
        "recorded_external_action": bool(spec.get("event")),
        "referral_handoff": referral_handoff,
        "commercial_projection": commercial_projection,
        "sent": False,
    }


def complete_send_task(
    conn,
    tid: str,
    *,
    create_event: bool = True,
    sent_at: Optional[str] = None,
    channel: str = "email",
    event_type: Optional[str] = "跟进",
    subject: Optional[str] = None,
    body: Optional[str] = None,
    contact_id: Optional[str] = None,
    update_status: Optional[str] = None,
    message_id: Optional[str] = None,
    attachments: Optional[list[str]] = None,
    outcome: Optional[str] = None,
    linkedin_result: Optional[str] = None,
    source: str = "预约发送自动登记",
    actor: str = "web",
) -> dict:
    t = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    if not t:
        raise TaskCompletionError(404, "task not found")
    cid = t["customer_id"]
    linkedin_result = str(linkedin_result or "").strip().lower() or None
    if linkedin_result not in {None, "connection_request_sent", "message_sent"}:
        raise TaskCompletionError(400, "linkedin_result 仅支持 connection_request_sent/message_sent")
    if linkedin_result and str(channel or "").lower() != "linkedin":
        raise TaskCompletionError(400, "LinkedIn执行结果必须使用 linkedin 渠道")
    if linkedin_result == "connection_request_sent":
        outcome = outcome or "已发送LinkedIn连接邀请；等待对方接受后再发送通过后消息"
        if source == "预约发送自动登记":
            source = "LinkedIn人工执行登记"
    elif linkedin_result == "message_sent":
        outcome = outcome or "LinkedIn已连接并已发送通过后消息"
        if source == "预约发送自动登记":
            source = "LinkedIn人工执行登记"

    if t["sent_event_id"]:
        prior_event = conn.execute(
            """SELECT id,customer_id,channel,direction,occurred_at_bj,message_id
               FROM events WHERE id=?""",
            (t["sent_event_id"],),
        ).fetchone()
        clear_reason = None
        if not prior_event:
            clear_reason = "预约发送事件已被删除，指针清空"
        else:
            task_created = _dt(t["created_at"])
            event_at = _dt(prior_event["occurred_at_bj"])
            old_message_id = str(prior_event["message_id"] or "").strip()
            new_message_id = str(message_id or "").strip()
            if str(prior_event["customer_id"] or "") != str(cid):
                clear_reason = "sent_event_id 指向其他客户事件；按本次发送重新建事件"
            elif str(prior_event["direction"] or "").lower() not in {"out", "outbound"}:
                clear_reason = "sent_event_id 不是外发事件；按本次发送重新建事件"
            elif str(prior_event["channel"] or "").lower() != str(channel or "").lower():
                clear_reason = "sent_event_id 渠道与本次发送不一致；按本次发送重新建事件"
            elif task_created and event_at and event_at < task_created:
                clear_reason = "sent_event_id 指向本待办创建前的历史发送；不得复用为本次发送事件"
            elif old_message_id and new_message_id and old_message_id != new_message_id:
                clear_reason = "sent_event_id 的 Message-ID 与本次发送不同；不得复用旧发送事件"
        if clear_reason:
            SV.log_change(
                conn, "tasks", tid, "sent_event_id", t["sent_event_id"], None,
                reason=clear_reason, actor=actor,
            )
            conn.execute("UPDATE tasks SET sent_event_id=NULL WHERE id=?", (tid,))
            t = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()

    eid = None
    if create_event:
        if t["sent_event_id"]:
            eid = t["sent_event_id"]
        else:
            if channel not in TAX.CHANNELS:
                raise TaskCompletionError(400, f"channel 需为 {'/'.join(TAX.CHANNELS)}，收到 {channel!r}")
            when = sent_at or now_str()
            event_body = body or t["note"]
            eid = C.add_event(
                conn, IdGen(conn, "events", "EVT"), cid,
                channel=channel, direction="out", event_type=event_type or None,
                occurred_at_bj=when, subject=(subject or t["action"] or None),
                body=event_body, contact_id=contact_id, source=source,
                message_id=message_id, attachments=attachments, outcome=outcome,
            )
            if eid:
                S.index_events(conn, [eid])
                _touch(conn, cid, when, update_status, actor=actor)

    done = now_str()
    sets, vals = [
        "status=?", "done_at=?", "updated_at=?",
        "processing_state='done'",
        "claimed_by=NULL", "claimed_at=NULL", "lease_until=NULL",
    ], ["done", done, done]
    if eid:
        sets.append("sent_event_id=?")
        vals.append(eid)
    vals.append(tid)
    # Make completion idempotent across concurrent delivery callbacks. Only the
    # caller that atomically transitions a non-done Task to done may emit the
    # status change. A racing callback reuses the already persisted event pointer.
    cur = conn.execute(
        f"UPDATE tasks SET {', '.join(sets)} WHERE id=? AND status<>'done'", vals
    )
    transitioned = cur.rowcount == 1
    if not transitioned:
        if eid:
            conn.execute(
                """UPDATE tasks
                   SET sent_event_id=COALESCE(sent_event_id,?),updated_at=COALESCE(updated_at,?)
                   WHERE id=?""",
                (eid, done, tid),
            )
        current = conn.execute("SELECT sent_event_id FROM tasks WHERE id=?", (tid,)).fetchone()
        if current and current["sent_event_id"]:
            eid = current["sent_event_id"]
    if transitioned:
        SV.log_change(
            conn, "tasks", tid, "status", t["status"], "done",
            reason="预约发送完成", actor=actor,
        )
    if transitioned and eid and eid != t["sent_event_id"]:
        SV.log_change(
            conn, "tasks", tid, "sent_event_id", t["sent_event_id"], eid,
            reason="预约发送自动登记事件", actor=actor,
        )

    next_tid = None
    if create_event:
        t_after = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        anchor = sent_at or (t_after["due_date"] if t_after else None) or done
        if linkedin_result == "connection_request_sent":
            next_tid = _auto_linkedin_connection_check(
                conn, customer_id=cid, source_task=t_after,
                source_event_id=eid, base_time=anchor,
                contact_id=contact_id, actor=actor,
            )
        else:
            next_tid = _auto_next_task_from_note(
                conn, customer_id=cid, source_task=t_after,
                source_event_id=eid, base_time=anchor, actor=actor,
            )
    commercial_projection = _project_commercial_safe(
        conn, event_id=eid
    )
    return {
        "task_id": tid, "event_id": eid, "next_task_id": next_tid,
        "commercial_projection": commercial_projection,
    }
