"""Close stale conditional follow-up tasks after a verified real customer reply.

This service is intentionally conservative: it only closes open ``follow_up`` tasks
whose text explicitly depends on *no reply*. It never closes ordinary action tasks,
never creates outbound work, and never touches scheduler jobs.
"""
from __future__ import annotations

import datetime
import re
from typing import Any

from db import IdGen, now_str
from importers import common as C
import email_mcp_client as EMC
import multi_sales_email_dispatch as PERSONAL_EMAIL
import notification_service as NS
import services as SV
import whatsapp_scheduler_client as WSC
import customer_followup_policy_v2_reply_router as POLICY_V2_REPLY_ROUTER
import customer_cadence_service as CCS

_P2_06_SAFE_ROUTE_LABELS = {
    "prepare_quote": "准备客户报价",
    "prepare_requested_material": "准备客户索取的资料",
    "research_referred_contact": "核查客户转介联系人",
}
_P2_06_SAFE_ROUTE_TASK_TYPES = {
    "prepare_quote": "reply_prepare_quote",
    "prepare_requested_material": "reply_prepare_material",
    "research_referred_contact": "contact_research",
}

def _p2_06_route_action(policy_v2_route: dict[str, Any], fallback: str) -> str:
    """Limited takeover: improve the internal review label only; never send."""
    if not policy_v2_route.get("authoritative_candidate"):
        return fallback
    nxt=str(policy_v2_route.get("next_action") or "")
    label=_P2_06_SAFE_ROUTE_LABELS.get(nxt)
    return f"{label}：{fallback}" if label else fallback

def _p2_06_task_type(policy_v2_route: dict[str, Any]) -> str:
    if not policy_v2_route.get("authoritative_candidate"):
        return "reply_review"
    return _P2_06_SAFE_ROUTE_TASK_TYPES.get(
        str(policy_v2_route.get("next_action") or ""), "reply_review"
    )

_NO_REPLY_RE = re.compile(
    r"(?:"
    r"若(?:仍)?(?:无|未收到|没有)(?:人工|客户|新|真实)?回复|"
    r"如(?:仍)?(?:无|未收到|没有)(?:人工|客户|新|真实)?回复|"
    r"如果(?:仍)?(?:无|未收到|没有)(?:人工|客户|新|真实)?回复|"
    r"(?:客户)?无新回复|无人工回复|仍无回复|未收到(?:客户)?回复|"
    r"\bif\s+(?:there\s+is\s+)?no\s+(?:customer\s+)?(?:reply|response)\b|"
    r"\bno\s+(?:customer\s+)?(?:reply|response)\b"
    r")",
    re.I,
)
_SYSTEM_CHAIN_MARKER = "【系统自动生成】本待办由上一条发送待办完成后，根据其备注中的后续分支创建。"


def _dt(value: Any) -> datetime.datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.datetime.fromisoformat(text[:19])
    except ValueError:
        return None

def opportunity_id_for_task(conn, task_id: str | None, *, customer_id: str | None = None) -> str | None:
    tid = str(task_id or "").strip()
    if not tid:
        return None
    if customer_id:
        row = conn.execute(
            "SELECT opportunity_id FROM tasks WHERE id=? AND customer_id=?",
            (tid, customer_id),
        ).fetchone()
    else:
        row = conn.execute("SELECT opportunity_id FROM tasks WHERE id=?", (tid,)).fetchone()
    return row["opportunity_id"] if row and row["opportunity_id"] else None



def is_conditional_no_reply_task(task: dict[str, Any]) -> bool:
    if task.get("status") != "open" or task.get("kind") != "follow_up":
        return False
    if str(task.get("task_type") or "").strip() == "no_reply_followup":
        return True
    action = str(task.get("action") or "")
    note = str(task.get("note") or "")
    if note.startswith(_SYSTEM_CHAIN_MARKER):
        return True
    return bool(_NO_REPLY_RE.search(action))


def _task_anchor(conn, task: dict[str, Any]) -> str | None:
    values: list[str] = []
    event_id = task.get("event_id")
    if event_id:
        row = conn.execute(
            "SELECT occurred_at_bj FROM events WHERE id=?", (event_id,)
        ).fetchone()
        if row and _dt(row["occurred_at_bj"]):
            values.append(str(row["occurred_at_bj"]).strip())
    if _dt(task.get("created_at")):
        values.append(str(task.get("created_at")).strip())
    return max(values) if values else None


def _has_running_dispatch(conn, task_id: str) -> bool:
    """Do not silently mark a task done while an already scheduled job may still fire."""
    email = conn.execute(
        """SELECT 1 FROM email_outbox WHERE task_id=?
           AND status IN ('scheduled','sending') LIMIT 1""",
        (task_id,),
    ).fetchone()
    if email:
        return True
    wa = conn.execute(
        """SELECT 1 FROM whatsapp_outbox WHERE task_id=?
           AND status IN ('scheduled','sending','awaiting_confirmation') LIMIT 1""",
        (task_id,),
    ).fetchone()
    return bool(wa)


REPLY_REVIEW_MARKER = "【客户新回复待处理】"


def _summary_text(value: Any, limit: int = 96) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if not text:
        return "请打开客户时间线查看回复内容"
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


_ACK_ONLY = {
    "ok", "okay", "thanks", "thank you", "thank u", "ok thanks", "okay thanks",
    "ok thank you", "okay thank you", "noted", "received", "received thanks",
    "got it", "understood", "sounds good", "all good", "no worries", "no worries sir",
    "ok thank u s", "好的", "好", "收到", "已收到", "谢谢", "多谢", "明白", "了解",
    "好的谢谢", "收到谢谢", "谢谢你", "没问题",
}

_ACK_EMOJI = {
    "👍", "👎", "❤", "❤️", "🙏", "👌", "✅", "😊", "🙂", "👏", "🤝", "🙌", "🎉", "💯",
}
_GMAIL_REACTION_MARKER = "emojireactionemail"


def _is_ack_emoji_only(value: str) -> bool:
    # Ignore presentation selectors / joiners / skin-tone modifiers so common reaction
    # variants such as 👍🏻 and ❤️ compare to the same acknowledgement token.
    cleaned = "".join(
        ch for ch in value.strip()
        if ch not in {"\ufe0f", "\u200d"} and not (0x1F3FB <= ord(ch) <= 0x1F3FF)
    )
    normalized = {x.replace("\ufe0f", "").replace("\u200d", "") for x in _ACK_EMOJI}
    return cleaned in normalized


def is_acknowledgement_only(value: Any) -> bool:
    """Tiny fail-safe classifier for messages that clearly need no follow-up action.

    Only short exact acknowledgements are suppressed. Anything with extra business content
    remains actionable and therefore creates/refreshes the reply-review task.
    """
    raw = str(value or "").strip()
    if not raw:
        return False
    # Gmail reaction notifications include the entire quoted thread after the reaction,
    # so length/text-content checks would otherwise mistake quoted business text for a
    # fresh customer request. The marker belongs to Gmail's generated reaction email.
    if _GMAIL_REACTION_MARKER in raw.lower():
        return True
    if _is_ack_emoji_only(raw):
        return True
    text = raw.lower()
    if len(text) > 48:
        return False
    text = re.sub(r"[\s\u00a0]+", " ", text)
    text = re.sub(r"^[\s.,!?;:，。！？；：~～]+|[\s.,!?;:，。！？；：~～]+$", "", text)
    return text in _ACK_ONLY


def _close_ack_only_review_tasks(
    conn, customer_id: str, reply_event_id: str, *, actor: str = "system"
) -> list[str]:
    """Retire stale review tasks created before an acknowledgement was classified safely."""
    rows = conn.execute(
        """SELECT id FROM tasks
           WHERE customer_id=? AND event_id=? AND status='open' AND task_type='reply_review'
             AND note LIKE ?
           ORDER BY id""",
        (customer_id, reply_event_id, REPLY_REVIEW_MARKER + "%"),
    ).fetchall()
    closed: list[str] = []
    for row in rows:
        done = now_str()
        cur = conn.execute(
            "UPDATE tasks SET status='done',done_at=?,updated_at=? WHERE id=? AND status='open'",
            (done, done, row["id"]),
        )
        if cur.rowcount != 1:
            continue
        SV.log_change(
            conn, "tasks", row["id"], "status", "open", "done",
            reason=f"回复 {reply_event_id} 判定为纯确认/Reaction，无需人工处理", actor=actor,
        )
        closed.append(row["id"])
    return closed


def _honor_explicit_no_reply_decision(
    conn, customer_id: str, reply_event_id: str, *, actor: str,
) -> dict[str, Any] | None:
    """A human no-reply decision is terminal for THIS event, not the customer.

    Historical tasks can be policy-routed to different task types. Match the
    exact source event and an audited manual decision, not generic 'done'.
    """
    decision = conn.execute(
        """SELECT t.id FROM tasks t
           WHERE t.customer_id=? AND (t.event_id=? OR t.source_event_id=?)
             AND t.status='done' AND t.note LIKE ?
             AND EXISTS (
                 SELECT 1 FROM change_log ch
                 WHERE ch.entity='tasks' AND ch.entity_id=t.id
                   AND ch.field='status' AND ch.old_value='open'
                   AND ch.new_value='done'
                   AND (ch.reason LIKE '人工判断客户回复无需继续回复%'
                        OR ch.reason LIKE '本人判断已核验客户回复无需继续回复%'
                        OR (ch.actor='ai_reply_strategy' AND ch.reason LIKE 'AI 商务策略判断无需即时回复%'))
             )
           ORDER BY t.id DESC LIMIT 1""",
        (customer_id, reply_event_id, reply_event_id, REPLY_REVIEW_MARKER + "%"),
    ).fetchone()
    if not decision:
        return None
    reopened = conn.execute(
        """SELECT id FROM tasks WHERE customer_id=?
           AND (event_id=? OR source_event_id=?)
           AND status='open' AND kind='action' AND note LIKE ?
           ORDER BY id""",
        (customer_id, reply_event_id, reply_event_id, REPLY_REVIEW_MARKER + "%"),
    ).fetchall()
    closed = []
    for row in reopened:
        timestamp = now_str()
        if conn.execute(
            """UPDATE tasks SET status='done',done_at=?,updated_at=?
               WHERE id=? AND status='open'""",
            (timestamp, timestamp, row["id"]),
        ).rowcount:
            SV.log_change(
                conn, "tasks", row["id"], "status", "open", "done",
                reason=f"原始事件 {reply_event_id} 已由 {decision['id']} 人工确认无需回复；关闭重复恢复待办",
                actor=actor,
            )
            closed.append(row["id"])
    return {
        "id": None, "created": False, "updated": False,
        "handledByNoReplyDecision": True,
        "decisionTaskId": decision["id"], "closed": closed,
    }


def _is_test_customer(customer: dict[str, Any] | None) -> bool:
    if not customer:
        return False
    name = str(customer.get('name') or '').strip().lower()
    notes = str(customer.get('notes') or '').strip().lower()
    return bool(re.search(r'(?:^|[\s–—_-])(test|测试)(?:$|[\s–—_-])', name)) or '测试客户' in notes or 'test customer' in notes


def _latest_reliable_reply(conn, customer_id: str):
    return conn.execute(
        """SELECT id,channel,subject,body,occurred_at_bj FROM events
           WHERE customer_id=? AND direction='in'
             AND (event_type='客户回复' OR (channel='web_form' AND event_type='询价'))
             AND COALESCE(occurred_at_bj,'')<>''
           ORDER BY occurred_at_bj DESC,id DESC LIMIT 1""",
        (customer_id,),
    ).fetchone()


def reconcile_all_reply_review_tasks(conn) -> dict[str, Any]:
    """Repair reply-review lifecycle for already imported CRM events.

    This is intentionally event-driven and conservative: acknowledgement-only replies stay
    timeline-only; a reliable later outbound or explicit later work task counts as handled;
    otherwise the newest real reply gets exactly one visible review task. No outbox is created.
    """
    customer_ids = {
        r['customer_id'] for r in conn.execute(
            """SELECT DISTINCT customer_id FROM events
               WHERE direction='in'
                 AND (event_type='客户回复' OR (channel='web_form' AND event_type='询价'))
                 AND COALESCE(customer_id,'')<>''"""
        ).fetchall()
    }
    result = {
        'customersChecked': 0, 'created': [], 'updated': [], 'closed': [],
        'acknowledgementOnly': [], 'handled': [], 'skippedNoTimestamp': [],
    }
    for customer_id in sorted(customer_ids):
        customer_row = conn.execute("SELECT id,name,notes FROM customers WHERE id=?", (customer_id,)).fetchone()
        if customer_row and _is_test_customer(dict(customer_row)):
            continue
        latest = _latest_reliable_reply(conn, customer_id)
        if not latest:
            result['skippedNoTimestamp'].append(customer_id)
            continue
        result['customersChecked'] += 1
        if is_acknowledgement_only(latest['body']):
            result['acknowledgementOnly'].append(latest['id'])
            ack = ensure_reply_review_task(
                conn, customer_id, reply_event_id=latest['id'], channel=latest['channel'],
                subject=latest['subject'], body=latest['body'], reply_at_bj=latest['occurred_at_bj'],
                actor='system',
            )
            result['closed'].extend(ack.get('closed') or [])
            continue
        review = ensure_reply_review_task(
            conn, customer_id, reply_event_id=latest['id'], channel=latest['channel'],
            subject=latest['subject'], body=latest['body'], reply_at_bj=latest['occurred_at_bj'],
            actor='system',
        )
        if review.get('created') and review.get('id'):
            result['created'].append(review['id'])
        elif review.get('updated') and review.get('id'):
            result['updated'].append(review['id'])
        elif (review.get('handledByOutbound') or review.get('handledByExistingTask')
              or review.get('handledByNoReplyDecision')):
            result['handled'].append(latest['id'])
            result['closed'].extend(review.get('closed') or [])
    for key in ('created', 'updated', 'closed', 'acknowledgementOnly', 'handled', 'skippedNoTimestamp'):
        result[key] = sorted(set(result[key]))
    return result


def ensure_reply_review_task(
    conn,
    customer_id: str,
    *,
    reply_event_id: str,
    channel: str,
    subject: str | None = None,
    body: str | None = None,
    reply_at_bj: str | None = None,
    opportunity_id: str | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Ensure one visible, non-send action exists for unhandled real customer replies.

    Multiple new messages from the same customer coalesce into one open review task. A later
    reply after the user completes that task creates a fresh task. The task due time is the
    time CRM discovered the actionable reply, not a substitute for the event occurrence time.
    """
    if is_acknowledgement_only(body):
        closed = _close_ack_only_review_tasks(
            conn, customer_id, reply_event_id, actor=actor,
        )
        return {
            "id": None, "created": False, "updated": False,
            "acknowledgementOnly": True,
            "closed": closed,
        }
    from reply_next_action_policy import supersede_review_on_new_reply
    supersede_review_on_new_reply(conn,customer_id,reply_event_id)
    resolved = _honor_explicit_no_reply_decision(
        conn, customer_id, reply_event_id, actor=actor,
    )
    if resolved is not None:
        return resolved
    # P2-06 limited takeover: the router may specialize the internal task type
    # for high-confidence customer-authored quote/material requests.  Sending
    # authority remains unchanged: any resulting draft still requires approval.
    try:
        policy_v2_route = POLICY_V2_REPLY_ROUTER.route_customer(conn, customer_id)
    except Exception as exc:
        policy_v2_route = {
            "read_only": True, "route": "review", "next_action": "human_review",
            "reason": "router_error_fail_safe", "authoritative_candidate": False,
            "error": type(exc).__name__,
        }
    event_row = conn.execute(
        "SELECT occurred_at_bj FROM events WHERE id=? AND customer_id=? AND direction='in'",
        (reply_event_id, customer_id),
    ).fetchone()
    reliable_reply_at = str(reply_at_bj or (event_row['occurred_at_bj'] if event_row else '') or '').strip() or None
    if _dt(reliable_reply_at):
        if opportunity_id:
            newer_reply = conn.execute(
                """SELECT e.id,e.occurred_at_bj FROM events e
                   JOIN email_inbound i ON i.event_id=e.id
                   JOIN tasks t ON t.id=i.task_id
                   WHERE e.customer_id=? AND e.direction='in' AND e.id<>?
                     AND (e.event_type='客户回复' OR (e.channel='web_form' AND e.event_type='询价'))
                     AND t.opportunity_id=? AND COALESCE(e.occurred_at_bj,'')>?
                   ORDER BY e.occurred_at_bj ASC,e.id ASC LIMIT 1""",
                (customer_id, reply_event_id, opportunity_id, reliable_reply_at),
            ).fetchone()
        else:
            newer_reply = conn.execute(
                """SELECT id,occurred_at_bj FROM events
                   WHERE customer_id=? AND direction='in' AND id<>?
                     AND (event_type='客户回复' OR (channel='web_form' AND event_type='询价'))
                     AND COALESCE(occurred_at_bj,'')>?
                   ORDER BY occurred_at_bj ASC,id ASC LIMIT 1""",
                (customer_id, reply_event_id, reliable_reply_at),
            ).fetchone()
        if newer_reply:
            return {
                "id": None, "created": False, "updated": False,
                "handledByNewerReply": True, "newerReplyEventId": newer_reply['id'],
            }
        if opportunity_id:
            later_outbound = conn.execute(
                """SELECT e.id,e.occurred_at_bj FROM events e
                   JOIN email_outbox o ON o.crm_event_id=e.id
                   JOIN tasks t ON t.id=o.task_id
                   WHERE e.customer_id=? AND e.direction='out' AND t.opportunity_id=?
                     AND COALESCE(e.occurred_at_bj,'')>?
                   ORDER BY e.occurred_at_bj DESC,e.id DESC LIMIT 1""",
                (customer_id, opportunity_id, reliable_reply_at),
            ).fetchone()
        else:
            later_outbound = conn.execute(
                """SELECT id,occurred_at_bj FROM events
                   WHERE customer_id=? AND direction='out' AND COALESCE(occurred_at_bj,'')>?
                   ORDER BY occurred_at_bj DESC,id DESC LIMIT 1""",
                (customer_id, reliable_reply_at),
            ).fetchone()
        if later_outbound:
            closed = close_reply_review_tasks_after_outbound(
                conn, customer_id, outbound_event_id=later_outbound['id'],
                outbound_at_bj=later_outbound['occurred_at_bj'], opportunity_id=opportunity_id, actor=actor,
            )
            return {
                "id": None, "created": False, "updated": False,
                "handledByOutbound": True, "outboundEventId": later_outbound['id'],
                "closed": closed['closed'],
            }
        if opportunity_id:
            later_task = conn.execute(
                """SELECT id,status,kind,created_at FROM tasks
                   WHERE customer_id=? AND opportunity_id=? AND kind IN ('action','follow_up','waiting')
                     AND COALESCE(note,'') NOT LIKE ? AND COALESCE(created_at,'')>?
                   ORDER BY created_at ASC,id ASC LIMIT 1""",
                (customer_id, opportunity_id, REPLY_REVIEW_MARKER + "%", reliable_reply_at),
            ).fetchone()
        else:
            later_task = conn.execute(
                """SELECT id,status,kind,created_at FROM tasks
                   WHERE customer_id=? AND kind IN ('action','follow_up','waiting')
                     AND COALESCE(note,'') NOT LIKE ? AND COALESCE(created_at,'')>?
                   ORDER BY created_at ASC,id ASC LIMIT 1""",
                (customer_id, REPLY_REVIEW_MARKER + "%", reliable_reply_at),
            ).fetchone()
        if later_task:
            return {
                "id": None, "created": False, "updated": False,
                "handledByExistingTask": True, "existingTaskId": later_task['id'],
            }
    channel_key = str(channel or "").strip().lower()
    if channel_key == "whatsapp":
        channel_name = "WhatsApp"
        rule_channel = "whatsapp"
        action_prefix = "处理客户新回复"
    elif channel_key == "web_form":
        channel_name = "官网表单"
        rule_channel = "email"
        action_prefix = "处理客户官网询盘"
    else:
        channel_name = "Email"
        rule_channel = "email"
        action_prefix = "处理客户新回复"
    summary = _summary_text(subject or body)
    action = f"{action_prefix}（{channel_name}）：{summary}"
    action = _p2_06_route_action(policy_v2_route, action)
    routed_task_type = _p2_06_task_type(policy_v2_route)
    now = now_str()
    note = (
        f"{REPLY_REVIEW_MARKER}\n"
        f"最新回复事件：{reply_event_id}\n"
        f"渠道：{channel_name}\n"
        f"客户回复时间（北京）：{reply_at_bj or '未可靠标准化'}\n"
        "先阅读回复并更新客户下一步；如需发送任何邮件/WhatsApp，仍须走原审批流程。"
    )
    if opportunity_id:
        existing = conn.execute(
            """SELECT * FROM tasks WHERE customer_id=? AND opportunity_id=? AND status='open' AND kind='action'
               AND note LIKE ? AND processing_state NOT IN ('awaiting_approval','loop_frozen','claimed')
               ORDER BY created_at DESC,id DESC LIMIT 1""",
            (customer_id, opportunity_id, REPLY_REVIEW_MARKER + "%"),
        ).fetchone()
    else:
        existing = conn.execute(
            """SELECT * FROM tasks WHERE customer_id=? AND opportunity_id IS NULL AND status='open' AND kind='action'
               AND note LIKE ? AND processing_state NOT IN ('awaiting_approval','loop_frozen','claimed')
               ORDER BY created_at DESC,id DESC LIMIT 1""",
            (customer_id, REPLY_REVIEW_MARKER + "%"),
        ).fetchone()
    if existing:
        old = dict(existing)
        conn.execute(
            """UPDATE tasks SET event_id=?,source_event_id=?,task_type=?,action=?,due_date=?,note=?,
               is_send=0,trigger_type=?,trigger_at=?,next_worker_at=?,processing_state='idle',updated_at=?
               WHERE id=?""",
            (
                reply_event_id, reply_event_id, routed_task_type, action,
                old.get("due_date") or now, note,
                "website_inquiry" if channel_key == "web_form" else "inbound_reply",
                reply_at_bj or now, now, now, old["id"],
            ),
        )
        if old.get("event_id") != reply_event_id:
            SV.log_change(
                conn, "tasks", old["id"], "event_id", old.get("event_id"), reply_event_id,
                reason="同一客户收到更新的真实回复，刷新待处理事项", actor=actor,
            )
        if old.get("task_type") != routed_task_type:
            SV.log_change(
                conn, "tasks", old["id"], "task_type", old.get("task_type"), routed_task_type,
                reason=f"Policy V2 根据最新真实回复 {reply_event_id} 重新路由待处理事项", actor=actor,
            )
        return {"id": old["id"], "created": False, "updated": True,
                "policyV2Route": policy_v2_route}

    tid = C.add_structured_task(
        conn, IdGen(conn, "tasks", "TSK"), customer_id,
        action=action, due_date=now, event_id=reply_event_id,
        kind="action", priority="A", note=note, is_send=0,
        task_type=routed_task_type,
        trigger_type="website_inquiry" if channel_key == "web_form" else "inbound_reply",
        trigger_at=reply_at_bj or now, max_attempts=1,
        requires_approval=True, auto_policy="analyze_reply",
        policy={
            "on_reply": "analyze_reply",
            "channel": rule_channel,
            "allow_channel_switch": False,
            "requires_approval": True,
        },
        opportunity_id=opportunity_id, source_event_id=reply_event_id, next_worker_at=now,
        event_scoped=True,
    )
    SV.log_change(
        conn, "tasks", tid, "status", None, "open",
        reason=f"收到真实客户回复 {reply_event_id}，创建待处理事项", actor=actor,
    )
    return {"id": tid, "created": True, "updated": False,
            "policyV2Route": policy_v2_route}


def close_reply_review_tasks_after_outbound(
    conn,
    customer_id: str,
    *,
    outbound_event_id: str,
    outbound_at_bj: str | None,
    opportunity_id: str | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Close reply-review tasks only when a confirmed outbound happened after the linked reply."""
    outbound_dt = _dt(outbound_at_bj)
    if not outbound_dt:
        return {"closed": [], "skippedNoTimestamp": True}
    closed: list[str] = []
    if opportunity_id:
        rows = conn.execute(
            """SELECT * FROM tasks WHERE customer_id=? AND opportunity_id=? AND status='open' AND kind='action'
               AND note LIKE ? ORDER BY created_at,id""",
            (customer_id, opportunity_id, REPLY_REVIEW_MARKER + "%"),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT * FROM tasks WHERE customer_id=? AND opportunity_id IS NULL AND status='open' AND kind='action'
               AND note LIKE ? ORDER BY created_at,id""",
            (customer_id, REPLY_REVIEW_MARKER + "%"),
        ).fetchall()
    for raw in rows:
        task = dict(raw)
        reply_event_id = task.get("event_id")
        if not reply_event_id:
            continue
        event = conn.execute(
            "SELECT occurred_at_bj FROM events WHERE id=? AND customer_id=? AND direction='in'",
            (reply_event_id, customer_id),
        ).fetchone()
        reply_dt = _dt(event["occurred_at_bj"] if event else None)
        if not reply_dt or outbound_dt <= reply_dt:
            continue
        done = now_str()
        cur = conn.execute(
            "UPDATE tasks SET status='done',done_at=?,updated_at=? WHERE id=? AND status='open'",
            (done, done, task["id"]),
        )
        if cur.rowcount != 1:
            continue
        SV.log_change(
            conn, "tasks", task["id"], "status", "open", "done",
            reason=(f"已确认后续外发 {outbound_event_id}（{outbound_at_bj}）晚于客户回复 "
                    f"{reply_event_id}，回复处理事项自动完成"),
            actor=actor,
        )
        closed.append(task["id"])
    return {"closed": closed, "skippedNoTimestamp": False}


def _mark_dispatch_attention(conn, table: str, outbox_id: str, detail: str) -> None:
    conn.execute(
        f"UPDATE {table} SET needs_attention=1,error=?,updated_at=? WHERE id=?",
        (detail, now_str(), outbox_id),
    )


def _cancel_invalidated_dispatches(conn, *, task: dict[str, Any], customer_id: str,
                                    reply_event_id: str, reply_at_bj: str) -> dict[str, Any]:
    """Try to stop durable no-reply sends after the customer has actually replied.

    Only scheduled jobs are auto-cancelled. Sending / awaiting-confirmation states remain
    fail-closed and require human review. CRM is marked cancelled only after the transport
    explicitly confirms cancellation.
    """
    cancelled: list[str] = []
    pending: list[str] = []
    failed: list[str] = []
    reason = f"客户已真实回复 {reply_event_id}（{reply_at_bj}），原无回复发送条件失效"

    emails = [dict(r) for r in conn.execute(
        """SELECT * FROM email_outbox WHERE task_id=?
           AND status IN ('scheduled','sending') ORDER BY updated_at,id""",
        (task['id'],),
    ).fetchall()]
    for outbox in emails:
        if outbox.get('status') != 'scheduled' or not outbox.get('email_mcp_msgid'):
            detail = reason + "；Email 已进入 sending 或缺少可确认的 MCP 任务 ID，未自动取消"
            _mark_dispatch_attention(conn, 'email_outbox', outbox['id'], detail)
            failed.append(outbox['id'])
            continue
        try:
            result = PERSONAL_EMAIL.cancel(conn,outbox,outbox['email_mcp_msgid'])
        except EMC.EmailMCPError as exc:
            detail = reason + f"；Email MCP 取消失败：{exc}"
            _mark_dispatch_attention(conn, 'email_outbox', outbox['id'], detail)
            failed.append(outbox['id'])
            continue
        if str(result.get('status') or '') != 'cancelled':
            detail = reason + f"；Email MCP 未明确确认 cancelled：{result}"
            _mark_dispatch_attention(conn, 'email_outbox', outbox['id'], detail)
            failed.append(outbox['id'])
            continue
        now = now_str()
        conn.execute(
            """UPDATE email_outbox SET status='cancelled',approval_status='revoked',
               approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,
               needs_attention=0,error=NULL,updated_at=? WHERE id=?""",
            (now, outbox['id']),
        )
        SV.log_change(conn, 'email_outbox', outbox['id'], 'status', outbox.get('status'), 'cancelled',
                      reason=reason + '；Email MCP 已确认取消', actor='system')
        NS.resolve_notifications_by_prefix(conn, f"stale-reply-draft:Email:{outbox['id']}:")
        cancelled.append(outbox['id'])

    wa_rows = [dict(r) for r in conn.execute(
        """SELECT * FROM whatsapp_outbox WHERE task_id=?
           AND status IN ('scheduled','sending','awaiting_confirmation') ORDER BY updated_at,id""",
        (task['id'],),
    ).fetchall()]
    for outbox in wa_rows:
        if outbox.get('status') != 'scheduled' or not outbox.get('bridge_task_id'):
            detail = reason + "；WhatsApp 已进入执行/人工确认阶段或缺少 Bridge 任务 ID，未自动取消"
            _mark_dispatch_attention(conn, 'whatsapp_outbox', outbox['id'], detail)
            failed.append(outbox['id'])
            continue
        try:
            result = WSC.cancel_task(
                bridge_task_id=outbox['bridge_task_id'],
                request_hash=outbox.get('content_hash'),
                reason=reason,
            )
        except WSC.WhatsAppSchedulerError as exc:
            detail = reason + f"；WhatsApp Scheduler 取消失败：{exc}"
            _mark_dispatch_attention(conn, 'whatsapp_outbox', outbox['id'], detail)
            failed.append(outbox['id'])
            continue
        state = str(result.get('state') or '')
        if state == 'cancelled':
            now = now_str()
            conn.execute(
                """UPDATE whatsapp_outbox SET status='cancelled',approval_status='revoked',
                   approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,
                   extension_status='cancelled',needs_attention=0,error=NULL,updated_at=? WHERE id=?""",
                (now, outbox['id']),
            )
            SV.log_change(conn, 'whatsapp_outbox', outbox['id'], 'status', outbox.get('status'), 'cancelled',
                          reason=reason + '；Scheduler 已确认取消', actor='system')
            NS.resolve_notification(conn, f"wa-stale-cancel-failed:{outbox['id']}")
            NS.resolve_notifications_by_prefix(conn, f"stale-reply-draft:WhatsApp:{outbox['id']}:")
            cancelled.append(outbox['id'])
        elif state == 'cancel_requested':
            detail = reason + "；Bridge 已接受取消请求，等待扩展确认"
            _mark_dispatch_attention(conn, 'whatsapp_outbox', outbox['id'], detail)
            pending.append(outbox['id'])
        else:
            detail = reason + f"；Scheduler 未返回可确认的取消状态：{result}"
            _mark_dispatch_attention(conn, 'whatsapp_outbox', outbox['id'], detail)
            failed.append(outbox['id'])
    return {'cancelled': cancelled, 'pending': pending, 'failed': failed}


def reconcile_conditional_no_reply_task_after_dispatch_cancelled(
    conn, task_id: str, *, actor: str = 'system'
) -> dict[str, Any]:
    """Close one invalidated no-reply task after all durable sends are truly stopped."""
    raw = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not raw:
        return {'closed': False, 'reason': 'task_not_found'}
    task = dict(raw)
    if not is_conditional_no_reply_task(task):
        return {'closed': False, 'reason': 'not_open_conditional_no_reply'}
    if _has_running_dispatch(conn, task_id):
        return {'closed': False, 'reason': 'dispatch_still_active'}
    anchor = _task_anchor(conn, task)
    anchor_dt = _dt(anchor)
    if not anchor_dt:
        return {'closed': False, 'reason': 'missing_anchor'}
    latest = conn.execute(
        """SELECT id,occurred_at_bj FROM events
           WHERE customer_id=? AND direction='in'
             AND (event_type='客户回复' OR (channel='web_form' AND event_type='询价'))
             AND COALESCE(occurred_at_bj,'')>? ORDER BY occurred_at_bj DESC,id DESC LIMIT 1""",
        (task['customer_id'], anchor),
    ).fetchone()
    if not latest or not _dt(latest['occurred_at_bj']):
        return {'closed': False, 'reason': 'no_later_reliable_reply'}
    done_at = now_str()
    cur = conn.execute(
        "UPDATE tasks SET status='done',done_at=?,updated_at=? WHERE id=? AND status='open'",
        (done_at, done_at, task_id),
    )
    if cur.rowcount != 1:
        return {'closed': False, 'reason': 'task_changed'}
    SV.log_change(
        conn, 'tasks', task_id, 'status', 'open', 'done',
        reason=(f"客户已真实回复（{latest['id']}，{latest['occurred_at_bj']}），且关联外部排程已确认停止；"
                "原无回复条件不再成立"),
        actor=actor,
    )
    NS.resolve_notifications_by_prefix(conn, f"reply-running-followup:{task_id}:")
    return {'closed': True, 'replyEventId': latest['id']}


def _notify_running_dispatch(conn, *, task: dict[str, Any], customer_id: str,
                             reply_event_id: str, reply_at_bj: str) -> None:
    key = f"reply-running-followup:{task['id']}:{reply_event_id}"
    if conn.execute("SELECT 1 FROM crm_notifications WHERE dedupe_key=?", (key,)).fetchone():
        return
    email = conn.execute(
        """SELECT id,status,send_at_beijing FROM email_outbox WHERE task_id=?
           AND status IN ('scheduled','sending') ORDER BY updated_at DESC LIMIT 1""",
        (task['id'],),
    ).fetchone()
    wa = conn.execute(
        """SELECT id,status,send_at_beijing FROM whatsapp_outbox WHERE task_id=?
           AND status IN ('scheduled','sending','awaiting_confirmation') ORDER BY updated_at DESC LIMIT 1""",
        (task['id'],),
    ).fetchone()
    details = []
    if email:
        details.append(f"Email {email['id']} / {email['status']} / {email['send_at_beijing'] or '未记录时间'}")
    if wa:
        details.append(f"WhatsApp {wa['id']} / {wa['status']} / {wa['send_at_beijing'] or '未记录时间'}")
    NS.upsert_notification(
        conn,
        dedupe_key=key,
        kind="reply_running_followup",
        severity="warning",
        title="客户已回复，但无回复跟进仍在排程",
        body=(
            f"客户回复事件 {reply_event_id}（{reply_at_bj}）已使待办 {task['id']} 的“无回复”条件失效；"
            f"但该待办已有运行中的排程，系统未自动把待办标记完成，也未擅自取消外部任务。"
            + (" 当前排程：" + "；".join(details) if details else "")
            + "。请先核对/取消排程，再关闭该待办。"
        ),
        customer_id=customer_id,
        outbox_id=email['id'] if email else None,
    )


def reconcile_all_invalidated_no_reply_followups(conn) -> dict[str, Any]:
    """Repair no-reply follow-ups invalidated while CRM/workers were offline.

    One newest reliably timestamped real reply per customer is enough because
    ``close_stale_no_reply_tasks`` compares it with each task anchor individually.
    The routine is idempotent: completed tasks disappear from the next scan and
    durable scheduler cancellation remains transport-confirmed/fail-closed.
    """
    customer_ids: set[str] = set()
    for raw in conn.execute(
        "SELECT * FROM tasks WHERE status='open' AND kind='follow_up' ORDER BY customer_id,id"
    ).fetchall():
        task = dict(raw)
        if is_conditional_no_reply_task(task) and task.get('customer_id'):
            customer_ids.add(task['customer_id'])

    totals = {
        'customersChecked': 0, 'closed': [], 'blockedRunning': [],
        'skippedNoTimestamp': 0,
    }
    for customer_id in sorted(customer_ids):
        latest = conn.execute(
            """SELECT id,occurred_at_bj FROM events
               WHERE customer_id=? AND direction='in'
                 AND (event_type='客户回复' OR (channel='web_form' AND event_type='询价'))
                 AND COALESCE(occurred_at_bj,'')<>''
               ORDER BY occurred_at_bj DESC,id DESC LIMIT 1""",
            (customer_id,),
        ).fetchone()
        if not latest:
            continue
        totals['customersChecked'] += 1
        result = close_stale_no_reply_tasks(
            conn, customer_id, reply_event_id=latest['id'],
            reply_at_bj=latest['occurred_at_bj'], actor='system',
        )
        totals['closed'].extend(result.get('closed') or [])
        totals['blockedRunning'].extend(result.get('blockedRunning') or [])
        if result.get('skippedNoTimestamp'):
            totals['skippedNoTimestamp'] += 1
    totals['closed'] = sorted(set(totals['closed']))
    totals['blockedRunning'] = sorted(set(totals['blockedRunning']))
    return totals


def close_stale_no_reply_tasks(
    conn,
    customer_id: str,
    *,
    reply_event_id: str,
    reply_at_bj: str | None,
    actor: str = "system",
) -> dict[str, Any]:
    """Close no-reply branches invalidated by a verified customer reply.

    The reply must have a reliable Beijing timestamp and must be later than the task
    anchor (source event time, otherwise task creation time). Tasks with an already
    scheduled/sending dispatch are left open and reported as blocked so another layer
    can cancel/reconcile the durable scheduler job explicitly.
    """
    reply_dt = _dt(reply_at_bj)
    if not reply_dt:
        return {"closed": [], "blockedRunning": [], "skippedNoTimestamp": True}

    closed: list[str] = []
    blocked: list[str] = []
    rows = conn.execute(
        "SELECT * FROM tasks WHERE customer_id=? AND status='open' AND kind='follow_up' ORDER BY id",
        (customer_id,),
    ).fetchall()
    for raw in rows:
        task = dict(raw)
        if not is_conditional_no_reply_task(task):
            continue
        anchor = _task_anchor(conn, task)
        anchor_dt = _dt(anchor)
        if not anchor_dt or reply_dt <= anchor_dt:
            continue
        cancel_result = None
        if _has_running_dispatch(conn, task["id"]):
            cancel_result = _cancel_invalidated_dispatches(
                conn, task=task, customer_id=customer_id,
                reply_event_id=reply_event_id, reply_at_bj=reply_at_bj,
            )
        if _has_running_dispatch(conn, task["id"]):
            blocked.append(task["id"])
            _notify_running_dispatch(
                conn, task=task, customer_id=customer_id,
                reply_event_id=reply_event_id, reply_at_bj=reply_at_bj,
            )
            continue
        done_at = now_str()
        cur = conn.execute(
            "UPDATE tasks SET status='done',done_at=?,updated_at=? WHERE id=? AND status='open'",
            (done_at, done_at, task["id"]),
        )
        if cur.rowcount != 1:
            continue
        reason = f"客户已真实回复（{reply_event_id}，{reply_at_bj}），原无回复条件不再成立"
        SV.log_change(
            conn, "tasks", task["id"], "status", "open", "done",
            reason=reason, actor=actor,
        )
        closed.append(task["id"])
    quiet = CCS.close_quiet_close_tasks(
        conn,
        customer_id,
        trigger_type="reply",
        trigger_id=reply_event_id,
        trigger_at=reply_at_bj,
        actor=actor,
    )
    closed.extend(quiet.get("closed") or [])
    return {
        "closed": sorted(set(closed)),
        "blockedRunning": blocked,
        "quietCloseClosed": quiet.get("closed") or [],
        "skippedNoTimestamp": False,
    }
