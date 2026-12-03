"""P1-03: materialize CRM V3 opportunity recommendations into durable Tasks.

Turns Opportunity next_best_action into one idempotent execution Task per active
opportunity. This layer never quotes, promises samples, writes customer copy,
approves, schedules, or sends.
"""
from __future__ import annotations

import datetime
import re
from email.utils import getaddresses
from typing import Any

from db import IdGen, now_str
from importers import common as C
import opportunity_service as OPS
import email_bounce_service as EBS
import services as SV

VERSION = "opportunity-task-materializer-v1"
MARKER = "【V3 Opportunity Task v1】"
_ACTION_RE = re.compile(r"^materialized_action=([a-z0-9_]+)$", re.M)

NON_MATERIALIZED_ACTIONS = {
    None, "execute_open_task", "review_outbound", "dispatch_decision",
    "wait_delivery", "resolve_blocker",
}

ACTION_SPECS: dict[str, dict[str, Any]] = {
    "research_company": {"task_type":"opportunity_research_company","kind":"action","is_send":0,"requires_approval":False,"priority":None,"channel":"any"},
    "research_contact": {"task_type":"contact_research","kind":"action","is_send":0,"requires_approval":False,"priority":None,"channel":"any","auto_policy":"research_contact"},
    "qualify_opportunity": {"task_type":"opportunity_qualify","kind":"action","is_send":0,"requires_approval":False,"priority":None,"channel":"any"},
    "prepare_outreach": {"task_type":"first_touch","kind":"action","is_send":1,"requires_approval":True,"priority":"A","channel":"any","auto_policy":"prepare_email"},
    "wait_reply": {"task_type":"opportunity_wait_reply","kind":"waiting","is_send":0,"requires_approval":False,"priority":None,"channel":"any"},
    "clarify_need": {"task_type":"opportunity_clarify_need","kind":"follow_up","is_send":1,"requires_approval":True,"priority":None,"channel":"any"},
    "prepare_quote_sample": {"task_type":"opportunity_prepare_quote_sample","kind":"action","is_send":0,"requires_approval":False,"priority":"A","channel":"any"},
    "follow_quote_sample": {"task_type":"opportunity_follow_quote_sample","kind":"follow_up","is_send":1,"requires_approval":True,"priority":None,"channel":"any"},
    "collect_trial_feedback": {"task_type":"opportunity_trial_feedback","kind":"follow_up","is_send":1,"requires_approval":True,"priority":None,"channel":"any"},
    "resolve_terms": {"task_type":"opportunity_resolve_terms","kind":"follow_up","is_send":1,"requires_approval":True,"priority":"A","channel":"any"},
    "review_nurture": {"task_type":"opportunity_nurture_review","kind":"waiting","is_send":0,"requires_approval":False,"priority":"C","channel":"any"},
    "explicit_next_action": {"task_type":"opportunity_explicit_action","kind":"action","is_send":0,"requires_approval":False,"priority":None,"channel":"any"},
    "wait_for_research": {"task_type":"opportunity_research_dependency","kind":"action","is_send":0,"requires_approval":False,"priority":"A","channel":"any"},
    "verify_commercial_identity": {"task_type":"opportunity_commercial_identity_gate","kind":"action","is_send":0,"requires_approval":False,"priority":"A","channel":"any","auto_policy":"human_review"},
}
_DEFAULT_DELAY_DAYS = {"wait_reply":3,"follow_quote_sample":3,"collect_trial_feedback":7,"review_nurture":30}
COMMUNICATION_ACTIONS = frozenset({"clarify_need","follow_quote_sample","collect_trial_feedback","resolve_terms"})
_BAD_EMAIL_VERIFY = frozenset({"退信","无MX","语法非法","封禁"})


def _dt(value: Any) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(str(value).strip()[:19])
    except (TypeError, ValueError):
        return None


def _due_at(opp: dict, recommendation: dict, now: datetime.datetime) -> str:
    explicit = _dt(recommendation.get("due_at") or opp.get("next_action_at"))
    if explicit:
        return explicit.strftime("%Y-%m-%d %H:%M:%S")
    delay = int(_DEFAULT_DELAY_DAYS.get(str(recommendation.get("action") or ""), 0))
    target = now + datetime.timedelta(days=delay)
    if delay:
        target = target.replace(hour=10, minute=0, second=0, microsecond=0)
    return target.strftime("%Y-%m-%d %H:%M:%S")


def _priority(opp: dict, spec: dict) -> str:
    return str(spec.get("priority") or {"high":"A","normal":"B","low":"C"}.get(str(opp.get("priority") or "normal"), "B"))


def _materialized_action(task: dict) -> str | None:
    note = str(task.get("note") or "")
    if MARKER not in note:
        return None
    m = _ACTION_RE.search(note)
    return m.group(1) if m else None


def _materialized_evidence_key(task: dict) -> str:
    for line in str(task.get("note") or "").splitlines():
        if line.startswith("commercial_evidence_key="):
            return line.split("=", 1)[1].strip()
    return ""


def _active_task_outbox(conn, task_id: str) -> bool:
    """Never invalidate an already prepared/approved in-flight customer message."""
    for table in ("email_outbox", "whatsapp_outbox"):
        if conn.execute(
            f"""SELECT 1 FROM {table} WHERE task_id=?
                AND status IN ('draft','awaiting_approval','approved','scheduled',
                               'sending','awaiting_confirmation') LIMIT 1""",
            (task_id,),
        ).fetchone():
            return True
    return False


def _open_linked_tasks(conn, opportunity_id: str) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM tasks WHERE opportunity_id=? AND status='open' ORDER BY created_at,id",
        (opportunity_id,),
    ).fetchall()]


def _cancel_materialized(conn, task: dict, *, reason: str, actor: str) -> None:
    before = dict(task)
    now = now_str()
    conn.execute(
        """UPDATE tasks SET status='cancelled',done_at=?,processing_state='idle',
           claimed_by=NULL,claimed_at=NULL,lease_until=NULL,updated_at=?
           WHERE id=? AND status='open'""", (now, now, task["id"]),
    )
    after = conn.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
    SV.log_changes(conn, "tasks", task["id"], before, dict(after) if after else {}, reason=reason, actor=actor)


def _task_note(opp: dict, recommendation: dict, action: str) -> str:
    products = ", ".join(opp.get("product_codes") or []) or "未明确"
    parts = [
        MARKER, f"materializer_version={VERSION}", f"materialized_action={action}",
        f"opportunity_id={opp['id']}", f"opportunity_stage={opp.get('stage') or ''}",
        f"opportunity_title={opp.get('title') or ''}", f"products={products}",
        f"application={opp.get('application') or '未明确'}",
        f"recommendation_reason={recommendation.get('reason') or ''}",
        f"commercial_evidence_key={recommendation.get('evidence_key') or ''}",
        f"research_dependency_task_id={recommendation.get('source_task_id') or ''}",
        f"communication_channel={((recommendation.get('communication_route') or {}).get('channel') or '')}",
        f"communication_contact_id={((recommendation.get('communication_route') or {}).get('contact_id') or '')}",
        "本 Task 由 V3 商机状态机自动物化；不得据此自动批准、排程或发送。",
    ]
    if action == "prepare_outreach":
        parts += [f"agent_source=opportunity:{opp['id']}", "agent_channel=auto", "V3 next_best_action=prepare_outreach", "仅允许进入真实 Provider → safety check → awaiting_approval；禁止自动发送。"]
    if action == "prepare_quote_sample":
        parts.append("P1-03 仅建立执行 Task；报价/样品/技术资料具体执行由 P1-04 处理。")
    return "\n".join(parts)


def _policy_for(action: str, spec: dict) -> dict:
    policy = {"channel":spec.get("channel") or "any","allow_channel_switch":False,"requires_approval":bool(spec.get("requires_approval"))}
    if action == "wait_reply":
        policy.update({"on_reply":"analyze_reply","on_no_reply":"prepare_followup","on_bounce":"disable_bounced_contact","after_max_attempts":"low_frequency"})
    elif action == "prepare_outreach":
        policy.update({"on_reply":"analyze_reply","on_bounce":"disable_bounced_contact","after_max_attempts":"low_frequency"})
    elif action in COMMUNICATION_ACTIONS:
        policy.update({"on_reply":"analyze_reply","on_bounce":"disable_bounced_contact","after_max_attempts":"low_frequency"})
    elif action == "research_contact":
        policy.update({"on_no_contact":"research_contact"})
    return policy


def _preferred_communication_channel(
    conn, customer_id: str, *, quote_event_id: str | None = None
) -> dict[str, Any]:
    email_row = conn.execute(
        """SELECT * FROM contacts WHERE customer_id=?
           AND TRIM(COALESCE(email,''))<>'' AND COALESCE(is_do_not_send,0)=0
           ORDER BY is_primary DESC,is_fallback DESC,id""",
        (customer_id,),
    ).fetchall()
    if quote_event_id:
        # A quote follow-up belongs to the actual buyer thread, not to the
        # oldest generic info@ record. Prefer the recipient on the SMTP-
        # accepted quotation, without bypassing current contact exclusions.
        sent = conn.execute(
            """SELECT to_addr FROM email_outbox
               WHERE customer_id=? AND crm_event_id=?
                 AND status IN ('sent','sent_archive_failed')
                 AND sent_at IS NOT NULL
                 AND COALESCE(smtp_status,'sent')='sent'
                 AND COALESCE(delivery_status,'smtp_accepted_all')='smtp_accepted_all'
                 AND last_bounce_at IS NULL
               ORDER BY sent_at DESC,id DESC LIMIT 1""",
            (customer_id, quote_event_id),
        ).fetchone()
        recipients = [
            address.strip().lower()
            for _, address in getaddresses([str(sent["to_addr"] or "")])
        ] if sent else []
        email_row = sorted(email_row, key=lambda raw: (
            0 if str(raw["email"] or "").strip().lower() in recipients else 1,
            0 if str(raw["name"] or "").strip() else 1,
            -int(raw["is_primary"] or 0),
            -int(raw["is_fallback"] or 0),
            str(raw["id"] or ""),
        ))
    for raw in email_row:
        contact = dict(raw)
        if str(contact.get("verify_result") or "") not in _BAD_EMAIL_VERIFY:
            return {"channel":"email","contact":contact,"evidence":"sendable_email_contact"}
    wa = EBS.select_accepted_whatsapp_candidate(conn, customer_id)
    if wa.get("contact"):
        return {
            "channel":"whatsapp","contact":wa["contact"],
            "evidence":wa.get("evidence"),"wa_rule":wa.get("rule"),
        }
    return {"channel":None,"contact":None,"evidence":"no_sendable_email_or_accepted_whatsapp"}


def _effective_spec(conn, opp: dict, recommendation: dict) -> tuple[dict, dict]:
    action = str(recommendation.get("action") or "")
    spec = dict(ACTION_SPECS[action])
    rec = dict(recommendation)
    if action not in COMMUNICATION_ACTIONS:
        return spec, rec
    quote_key = str(recommendation.get("evidence_key") or "")
    quote_event_id = quote_key[6:] if (
        action == "follow_quote_sample" and quote_key.startswith("quote:")
    ) else None
    route = _preferred_communication_channel(
        conn, opp["customer_id"], quote_event_id=quote_event_id)
    if not route.get("channel"):
        rec.update({
            "action":"research_contact",
            "label":"补齐可自动触达的联系人",
            "reason":str(recommendation.get("reason") or "") + "；当前没有可发 Email 或已有真实证据的 WhatsApp，先自动研究联系人",
            "communication_route":route,
        })
        return dict(ACTION_SPECS["research_contact"]), rec
    channel = str(route["channel"])
    spec["channel"] = channel
    spec["auto_policy"] = "prepare_whatsapp" if channel == "whatsapp" else "prepare_email"
    rec["communication_route"] = {
        "channel":channel,
        "contact_id":(route.get("contact") or {}).get("id"),
        "evidence":route.get("evidence"),
        "wa_rule":route.get("wa_rule"),
    }
    return spec, rec


def _create_task(conn, opp: dict, recommendation: dict, *, actor: str) -> tuple[dict, str]:
    action = str(recommendation.get("action") or "")
    spec, recommendation = _effective_spec(conn, opp, recommendation)
    action = str(recommendation.get("action") or action)
    due = _due_at(opp, recommendation, datetime.datetime.now())
    task_action = str(recommendation.get("label") or action)
    if action == "prepare_outreach":
        task_action = f"首轮开发：{opp.get('title') or opp['id']}；准备待审批触达草稿，禁止自动发送"
    tid, inserted = C.add_structured_task(
        conn, IdGen(conn, "tasks", "TSK"), opp["customer_id"],
        opportunity_id=opp["id"], action=task_action, due_date=due,
        kind=spec["kind"], priority=_priority(opp, spec),
        note=_task_note(opp, recommendation, action), is_send=int(bool(spec["is_send"])),
        task_type=spec["task_type"], trigger_type="opportunity_next_action",
        trigger_at=due, max_attempts=(4 if action == "wait_reply" else None),
        requires_approval=bool(spec["requires_approval"]), auto_policy=spec.get("auto_policy"),
        policy=_policy_for(action, spec), next_worker_at=due,
        source_task_id=recommendation.get("source_task_id"),
        return_created=True,
    )
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    if not row:
        raise RuntimeError("opportunity_task_not_created")
    task = dict(row)
    if not inserted:
        # The common idempotent task builder returns *closed* matching tasks
        # as well as active ones. It is not proof that a new task was created.
        # Previously we logged status=NULL -> open for this canceled row on
        # EVERY background tick, giving Chemvera 118 fake "completions".
        if task["status"] == "open":
            return task,"reused"
        prior=conn.execute(
            """SELECT actor,reason FROM change_log
               WHERE entity='tasks' AND entity_id=? AND field='status'
                 AND new_value='cancelled'
               ORDER BY id DESC LIMIT 1""",(tid,)
        ).fetchone()
        # Reopen only a task cancelled by this very materializer, for the
        # SAME stage/evidence/action and only without any mail/outbound.
        # A human-cancelled, delivered or superseded task remains closed.
        may_resume=bool(
            task["status"] == "cancelled"
            and prior and prior["actor"] == "opportunity_task_worker"
            and "opportunity-task-materializer-" in str(prior["reason"] or "")
            and _materialized_action(task) == action
            and f"opportunity_stage={opp['stage']}" in
                str(task.get("note") or "").splitlines()
            and not _active_task_outbox(conn,tid)
            and not task.get("claimed_by")
            and not conn.execute(
                """SELECT 1 FROM change_log WHERE entity='tasks'
                   AND entity_id=? AND changed_at>=(
                     SELECT MAX(changed_at) FROM change_log
                     WHERE entity='tasks' AND entity_id=? AND field='status'
                       AND new_value='cancelled')
                   AND actor IN ('web','human','user') LIMIT 1""",
                (tid,tid)).fetchone()
        )
        if may_resume:
            now=now_str()
            count=conn.execute(
                """UPDATE tasks SET status='open',done_at=NULL,
                          action=?,note=?,due_date=?,trigger_at=?,
                          next_worker_at=?,updated_at=?,worker_state='pending'
                   WHERE id=? AND status='cancelled'""",
                (task_action,_task_note(opp,recommendation,action),
                 due,due,due,now,tid)
            ).rowcount
            if count:
                SV.log_change(conn,"tasks",tid,"status","cancelled","open",
                    actor=actor,reason=(
                        f"{VERSION}：恢复之前由物化器自行取消的相同商机待办；"
                        "仅一次真实状态恢复，不建立新任务或外发"))
                return dict(conn.execute(
                    "SELECT * FROM tasks WHERE id=?",(tid,)).fetchone()),"resumed"
        return task,"historical_task_closed"
    if action=="verify_commercial_identity":
        conn.execute(
          """UPDATE tasks SET processing_state='needs_human',
             worker_state='needs_human',is_send=0
             WHERE id=? AND status='open'""",(tid,))
        task=dict(conn.execute("SELECT * FROM tasks WHERE id=?",(tid,)).fetchone())
    SV.log_change(
        conn, "tasks", tid, "status", None, "open",
        reason=f"{VERSION}：Opportunity {opp['id']} / {opp.get('stage')} / next_best_action={action} 物化为结构化执行 Task；未创建外发",
        actor=actor,
    )
    return task,"created"


def _superseded_legacy_research(task: dict, stage: str) -> bool:
    """Retire only idle, machine-origin research superseded by commercial stages.

    An in-progress claim, an unresolved human identity gate or a customer-facing
    outbox remains authoritative and must NEVER be silently cancelled.
    """
    return bool(
        stage in {"qualified", "quote_sample", "trial", "negotiating"}
        and task.get("task_type") in {"opportunity_research_company", "contact_research"}
        and task.get("trigger_type") == "opportunity_next_action"
        and str(task.get("note") or "").startswith(MARKER)
        and not _materialized_action(task)
        and not task.get("claimed_by")
        and str(task.get("processing_state") or "idle") in {"idle", "pending"}
        and str(task.get("worker_state") or "pending") not in {"needs_human", "running", "claimed"}
    )


def _protected_linked_task(conn, task: dict) -> bool:
    """Never retire a human-held, claimed or externally in-flight task as a duplicate."""
    state = str(task.get("processing_state") or "idle")
    worker_state = str(task.get("worker_state") or "pending")
    return bool(task.get("claimed_by") or state in {"claimed", "processing", "running", "needs_human"}
                or worker_state in {"claimed", "running", "needs_human"}
                or _active_task_outbox(conn, task["id"]))


def _blocked_commercial_identity_action(conn,opp:dict,recommendation:dict) -> dict | None:
    """Escalate identity only after the internal country/entity Worker lane.

    A research task marked done+needs_human is not an OPEN decision. Existing
    active research owns the dependency until it completes.
    """
    if not recommendation.get("blocked") or opp.get("stage") not in {
            "quote_sample","trial","negotiating"}:
        return None
    if recommendation.get("label")!="核实新询盘企业主体与最终目的地":
        return None
    if not conn.execute(
        """SELECT 1 FROM quotes WHERE opportunity_id=?
           UNION SELECT 1 FROM events
           WHERE customer_id=? AND direction IN ('in','inbound')
           AND event_type='客户回复' LIMIT 1""",
        (opp["id"],opp["customer_id"])).fetchone():
        return None
    current=conn.execute(
        """SELECT id,due_date FROM tasks WHERE customer_id=? AND status='open'
           AND task_type IN ('lanjing_existing_country_research',
                             'lanjing_existing_entity_check',
                             'opportunity_research_company')
           AND processing_state IN ('research_due','research_retry','processing')
           AND COALESCE(attempt_index,0)<3
           ORDER BY COALESCE(due_date,'9999-12-31'),id LIMIT 1""",
        (opp["customer_id"],)).fetchone()
    if current:
        return {
            "action":"wait_for_research",
            "label":"核实主体与目的地调查进展；等待现有研究任务的独立证据",
            "source_task_id":current["id"],
            "reason":"现有CRM Worker正在调查主体/国家；商机保留内部到期复核，"
                     "不得提前重复调查、假定身份已核实或外发邮件",
            "evidence_key":"commercial_identity_dependency:"+current["id"],
            "due_at":opp.get("next_action_at") or current["due_date"],
            "blocked":False,"auto_execute":True,
        }
    return {"action":"verify_commercial_identity",
            "label":"核实企业主体、目的地与采购方，解除报价商机阻塞",
            "reason":"已有实际商机证据，但公司主体和最终目的地仍缺独立核实；"
                     "必须人工确认，严禁自动发信或引用旧报价",
            "evidence_key":"commercial_identity_gate:"+opp["id"],
            "blocked":False,"auto_execute":False}


def _retire_obsolete_inquiry_identity_gates(conn, opp: dict, *, actor: str) -> list[str]:
    """Retire only untouched, machine-owned pre-quote identity blocks.

    These are obsolete policy artifacts, not compliance clearances. Human edits,
    claimed jobs and live messages are protected; historical audit is retained.
    """
    if opp.get("stage") != "quote_sample":
        return []
    customer=conn.execute(
        "SELECT source_primary FROM customers WHERE id=?", (opp["customer_id"],)
    ).fetchone()
    if not customer or customer["source_primary"]!="Email Inquiry":
        return []
    retired=[]
    for raw in conn.execute(
        """SELECT * FROM tasks WHERE opportunity_id=? AND status='open'
           AND task_type IN ('opportunity_commercial_identity_gate',
                             'opportunity_research_dependency',
                             'opportunity_research_company')""",
        (opp["id"],),
    ).fetchall():
        task=dict(raw)
        if not str(task.get("note") or "").startswith(MARKER):
            continue
        if (task["task_type"]=="opportunity_research_company"
                and "【AI初查已完成】" not in str(task.get("note") or "")):
            continue
        if task.get("claimed_by") or _active_task_outbox(conn,task["id"]):
            continue
        if conn.execute(
            """SELECT 1 FROM change_log WHERE entity='tasks' AND entity_id=?
               AND actor IN ('web','human','user')
               AND changed_at>=? LIMIT 1""",
            (task["id"],task.get("created_at") or ""),
        ).fetchone():
            continue
        _cancel_materialized(
            conn,task,actor=actor,
            reason=f"{VERSION}：客户真实询盘的报价/普通跟进不再要求法律主体人工身份门禁；"
                   "仅撤销系统自动产生的旧待办，未确认交易或出口合规，保留历史审计",
        )
        retired.append(task["id"])
    return retired


def materialize_opportunity(conn, opportunity_id: str, *, actor: str = "opportunity_task_worker") -> dict:
    opp = OPS.get_opportunity(conn, opportunity_id)
    retired_identity = _retire_obsolete_inquiry_identity_gates(conn,opp,actor=actor)
    linked = _open_linked_tasks(conn, opportunity_id)
    materialized = [x for x in linked if _materialized_action(x)]
    external = [x for x in linked if not _materialized_action(x)]

    # An approved/scheduled draft or a worker claim outranks a stale first row.
    # If two protected rows exist, retain both for manual reconciliation; never
    # silently retire either customer-facing commitment.
    protected = [t for t in materialized if _protected_linked_task(conn, t)]
    if len(protected) > 1:
        return {"opportunity_id": opportunity_id, "stage": opp["stage"],
                "status": "duplicate_protected_requires_review",
                "protected_task_ids": [t["id"] for t in protected], "created": False}
    canonical = (protected[0] if protected else materialized[0]) if materialized else None
    for extra in materialized:
        if canonical and extra["id"] != canonical["id"]:
            _cancel_materialized(conn, extra,
                reason=f"{VERSION}：同一商机存在重复空闲物化 Task，保留 {canonical['id']}", actor=actor)

    if opp["stage"] in OPS.CLOSED_STAGES:
        if canonical and _protected_linked_task(conn, canonical):
            return {"opportunity_id": opportunity_id, "stage": opp["stage"],
                    "status": "closed_protected_requires_review", "task_id": canonical["id"],
                    "created": False}
        retired = []
        if canonical:
            _cancel_materialized(conn, canonical, reason=f"{VERSION}：商机已进入 {opp['stage']}，关闭未完成物化 Task", actor=actor)
            retired.append(canonical["id"])
        return {"opportunity_id":opportunity_id,"stage":opp["stage"],"status":"closed","retired_task_ids":retired,"created":False}

    # Older opportunity-generated research rows can lack materialized_action.
    # Do not let these safe-to-retire idle tasks permanently mask a real
    # quote/sample/trial step. Never alter human tasks or in-flight messages.
    remaining_external = []
    retired_legacy = []
    for task in external:
        if _superseded_legacy_research(task, str(opp["stage"])) and not _active_task_outbox(conn, task["id"]):
            _cancel_materialized(conn, task,
                reason=f"{VERSION}：商业阶段 {opp['stage']} 已取代遗留空闲背调任务，保留历史审计，不外发",
                actor=actor)
            retired_legacy.append(task["id"])
        else:
            remaining_external.append(task)
    if remaining_external:
        return {"opportunity_id":opportunity_id,"stage":opp["stage"],
                "status":"existing_task","task_id":remaining_external[0]["id"],
                "retired_legacy_task_ids":retired_legacy,"created":False}

    # Newly inquired customers using a public mailbox can complete an
    # AI-assisted initial background report yet still lack independent proof
    # of their legal identity/destination. Preserve that single human-gated
    # research task; the report's profile_md alone must not cause a switch to
    # a fresh outbound/qualification Task or erase the outstanding identity
    # check on each orchestrator cycle.
    if (
        canonical
        and canonical.get("processing_state")=="needs_human"
        and "【AI初查已完成】" in str(canonical.get("note") or "")
    ):
        return {
            "opportunity_id":opportunity_id,"stage":opp["stage"],
            "status":"existing_task","task_id":canonical["id"],
            "needs_human":"company_identity_and_destination",
            "created":False,
        }

    if canonical and _active_task_outbox(conn, canonical["id"]):
        return {"opportunity_id": opportunity_id, "stage": opp["stage"],
                "status": "in_flight_outbox", "task_id": canonical["id"],
                "created": False}

    if canonical and _protected_linked_task(conn, canonical):
        return {"opportunity_id": opportunity_id, "stage": opp["stage"],
                "status": "protected_existing_task", "task_id": canonical["id"],
                "created": False}

    recommendation = OPS.next_best_action(conn, opportunity_id, exclude_task_id=canonical["id"] if canonical else None)
    action = recommendation.get("action")
    if recommendation.get("blocked") or action in NON_MATERIALIZED_ACTIONS:
        if canonical:
            _cancel_materialized(
                conn, canonical,
                reason=f"{VERSION}：当前 next_best_action={action or 'none'} 已由其他对象承接或商机被阻塞，撤销旧物化 Task",
                actor=actor,
            )
        return {
            "opportunity_id":opportunity_id,"stage":opp["stage"],
            "status":"blocked" if recommendation.get("blocked") else "not_needed",
            "recommendation":recommendation,"created":False,
        }

    spec = ACTION_SPECS.get(str(action))
    if not spec:
        return {"opportunity_id":opportunity_id,"stage":opp["stage"],"status":"unsupported_action","recommendation":recommendation,"created":False}

    if str(action) in COMMUNICATION_ACTIONS:
        spec, recommendation = _effective_spec(conn, opp, recommendation)
        action = str(recommendation.get("action") or action)

    if action == "prepare_outreach" and not str(opp.get("source_candidate_id") or "").strip():
        recommendation = {**recommendation,
            "action":"qualify_opportunity",
            "label":"确认商机来源与触达依据",
            "reason":"待触达商机缺少 source_candidate_id；先补齐来源证据，禁止直接生成外发",
        }
        action = "qualify_opportunity"
        spec = ACTION_SPECS[action]

    if (canonical and _materialized_action(canonical) == action
            and _materialized_evidence_key(canonical) == str(recommendation.get("evidence_key") or "")
            and f"opportunity_stage={opp['stage']}" in str(canonical.get("note") or "").splitlines()):
        return {"opportunity_id":opportunity_id,"stage":opp["stage"],"status":"reused","task_id":canonical["id"],"recommendation":recommendation,"created":False}

    if canonical:
        _cancel_materialized(
            conn, canonical,
            reason=f"{VERSION}：商机状态/事实已变化，next_best_action 从 {_materialized_action(canonical)} 更新为 {action}",
            actor=actor,
        )

    task,creation = _create_task(conn, opp, recommendation, actor=actor)
    return {
        "opportunity_id":opportunity_id,"stage":opp["stage"],"status":creation,
        "task_id":task["id"],"task_type":task.get("task_type"),
        "recommendation":recommendation,"created":creation=="created",
    }


def commercial_progress_snapshot(conn) -> dict:
    """Read-only business-stage coverage: a task is not a won opportunity."""
    stages=("qualified","quote_sample","trial","negotiating")
    marks=",".join("?" for _ in stages)
    rows=[dict(r) for r in conn.execute(
        "SELECT id,customer_id,stage,next_action,next_action_at FROM "
        f"sales_opportunities WHERE stage IN ({marks})",stages)]
    result={"active_commercial":len(rows),"open_linked_tasks":0,
            "autonomous_research_dependencies":0,"human_identity_gates":0,
            "missing_next_action_uncovered":0,"stage_counts":{},
            "outbound_created":False,"sample_shipped_assumed":False}
    for o in rows:
        result["stage_counts"][o["stage"]]=result["stage_counts"].get(o["stage"],0)+1
        open_task=conn.execute(
            "SELECT task_type,processing_state FROM tasks WHERE opportunity_id=? "
            "AND status='open' LIMIT 1",(o["id"],)).fetchone()
        if open_task:
            result["open_linked_tasks"]+=1
            if open_task["task_type"]=="opportunity_commercial_identity_gate":
                result["human_identity_gates"]+=1
            continue
        active_internal=conn.execute(
            """SELECT 1 FROM tasks WHERE customer_id=? AND status='open'
               AND task_type IN ('lanjing_existing_country_research',
                                  'lanjing_existing_entity_check')
               AND processing_state IN ('research_due','research_retry','processing')
               AND COALESCE(attempt_index,0)<3
               LIMIT 1""",(o["customer_id"],)).fetchone()
        if active_internal:
            result["autonomous_research_dependencies"]+=1
        elif not str(o.get("next_action") or "").strip():
            result["missing_next_action_uncovered"]+=1
    return result


def reconcile_missing_next_action_dates(conn, *, actor="opportunity_due_reconciler",
                                       now=None, limit=100):
    """Materialize a missing INTERNAL commercial decision deadline.

    Quote/sample stage by itself proves neither a quote nor a sample shipment.
    This is a review deadline, NEVER recipient send permission or a promise.
    Preserve human-specified dates and use existing evidence-backed
    recommendation dates when available.
    """
    today=now or datetime.datetime.now()
    due=today.replace(hour=10,minute=0,second=0,microsecond=0)
    if due<=today:due+=datetime.timedelta(days=1)
    while due.weekday()>=5:due+=datetime.timedelta(days=1)
    pending=[dict(r) for r in conn.execute(
        """SELECT * FROM sales_opportunities
          WHERE stage NOT IN ('won','lost')
            AND (next_action_at IS NULL OR trim(next_action_at)='')
          ORDER BY updated_at,id LIMIT ?""",
        (max(1,min(int(limit),500)),)).fetchall()]
    changes=[]
    for before in pending:
        rec=OPS.next_best_action(conn,before["id"])
        proposed=_dt(rec.get("due_at"))
        scheduled=(proposed or due).strftime("%Y-%m-%d %H:%M:%S")
        # Label represents a grounded internal review action, not customer
        # outreach, even when the model/heuristics report commercial interest.
        action=(str(before.get("next_action") or "").strip() or
                str(rec.get("label") or "").strip() or
                "内部复核商机证据并确定下一步")
        if (not rec.get("due_at")
                and str(before.get("stage"))=="quote_sample"):
            action="内部核实报价/样品状态与下一步："+action[:90]
        updated=conn.execute("""UPDATE sales_opportunities
           SET next_action=?,next_action_at=?,updated_at=?
           WHERE id=? AND (next_action_at IS NULL OR trim(next_action_at)='')
             AND stage=?""",
           (action,scheduled,now_str(),before["id"],before["stage"]))
        if not updated.rowcount:continue
        after=dict(conn.execute(
            "SELECT * FROM sales_opportunities WHERE id=?",
            (before["id"],)).fetchone())
        SV.log_changes(conn,"sales_opportunities",before["id"],before,after,
                       reason=("仅补缺失的商机内部下一动作日期；证据不足先核实，"
                               "不据此发送或承诺报价/样品"),actor=actor)
        changes.append({"id":before["id"],"next_action_at":scheduled,
                        "stage":before["stage"],"internal_review_only":True})
    if changes:conn.commit()
    return {"ok":True,"filled":len(changes),"items":changes,"sent":False}


def reconcile_stale_quote_validity_plans(conn, *, actor="opportunity_task_worker",
                                         limit=100):
    """Correct only the old auto-written validity blocker, not user plans.

    The CRM used to convert blank quote.valid_until into a permanent
    explicit_next_action. Restore feedback follow-up based on a genuinely
    sent quote. Neither the sent quote nor supplier terms are changed.
    """
    repaired=[]
    rows=conn.execute(
        """SELECT id FROM sales_opportunities
           WHERE stage='quote_sample' AND next_action IN (?,?)
           ORDER BY id LIMIT ?""",
        (*sorted(OPS._OUTDATED_AUTOMATIC_QUOTE_ACTIONS),
         max(1,min(int(limit),500))),
    ).fetchall()
    for item in rows:
        opp=OPS.get_opportunity(conn,item["id"])
        if not OPS.system_generated_stale_quote_terms_action(conn,opp):
            continue
        rec=OPS._quote_sample_action(conn,opp)
        if rec.get("action")!="follow_quote_sample":
            continue
        before=dict(conn.execute(
            "SELECT * FROM sales_opportunities WHERE id=?",(opp["id"],)
        ).fetchone())
        # A user may have changed ONLY the deadline after the system wrote
        # the stale label. Preserve that more recent manual scheduling.
        latest_due=conn.execute(
            """SELECT actor FROM change_log
               WHERE entity='sales_opportunities' AND entity_id=?
                 AND field='next_action_at' ORDER BY id DESC LIMIT 1""",
            (opp["id"],)).fetchone()
        system_due=(not latest_due or latest_due["actor"]==actor)
        due=(rec.get("due_at") if system_due else opp.get("next_action_at"))
        update=conn.execute(
            """UPDATE sales_opportunities SET next_action=?,next_action_at=?,
               updated_at=? WHERE id=? AND next_action=? AND stage='quote_sample'""",
            (rec["label"],due,now_str(),opp["id"],before["next_action"]),
        )
        if not update.rowcount:
            continue
        after=dict(conn.execute(
            "SELECT * FROM sales_opportunities WHERE id=?",(opp["id"],)
        ).fetchone())
        SV.log_changes(conn,"sales_opportunities",opp["id"],before,after,
            actor=actor,reason=(
                "报价已确认发送；自动生成的有效期缺失阻塞已失效，"
                "改为到期询问客户报价反馈；不编造报价有效期或承诺旧价格"))
        repaired.append({"opportunity_id":opp["id"],
                         "new_action":rec["label"],"due_at":due,
                         "human_deadline_preserved":not system_due})
    if repaired:
        conn.commit()
    return {"ok":True,"repaired":len(repaired),"items":repaired,
            "sent":False}


def reconcile(conn, *, limit: int = 200, actor: str = "opportunity_task_worker") -> dict:
    repaired_due=reconcile_missing_next_action_dates(
        conn,actor=actor,limit=max(1,min(int(limit or 200),500)))
    corrected_quote=reconcile_stale_quote_validity_plans(
        conn,actor=actor,limit=max(1,min(int(limit or 200),500)))
    rows = [dict(r) for r in conn.execute(
        """SELECT id FROM sales_opportunities
           ORDER BY CASE stage WHEN 'won' THEN 2 WHEN 'lost' THEN 2 ELSE 0 END,
                    CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END,
                    COALESCE(next_action_at,updated_at),id LIMIT ?""",
        (max(1, min(int(limit or 200), 500)),),
    ).fetchall()]
    items = [materialize_opportunity(conn, row["id"], actor=actor) for row in rows]
    return {
        "version":VERSION,"checked":len(items),
        "missing_next_action_dates_repaired":repaired_due,
        "stale_quote_validity_plans_repaired":corrected_quote,
        "created":sum(1 for x in items if x.get("created")),
        "resumed":sum(1 for x in items if x.get("status")=="resumed"),
        "reused":sum(1 for x in items if x.get("status") in {"reused","existing_task"}),
        "closed":sum(1 for x in items if x.get("status")=="closed"),
        "blocked":sum(1 for x in items if x.get("status")=="blocked"),
        "unsupported":sum(1 for x in items if x.get("status")=="unsupported_action"),
        "items":items,"commercial_progress":commercial_progress_snapshot(conn),
        "creates_outbox":False,"approves":False,"schedules":False,"sends":False,
    }


def preview(conn, *, limit: int = 200) -> dict:
    items = []
    for opp in OPS.list_opportunities(conn, active_only=True, limit=limit):
        linked = _open_linked_tasks(conn, opp["id"])
        if linked:
            items.append({"opportunity_id":opp["id"],"stage":opp["stage"],"status":"existing_task","task_id":linked[0]["id"]})
            continue
        rec = OPS.next_best_action(conn, opp["id"])
        items.append({
            "opportunity_id":opp["id"],"stage":opp["stage"],
            "status":"would_create" if rec.get("action") in ACTION_SPECS and not rec.get("blocked") else "not_needed",
            "recommendation":rec,
        })
    return {"version":VERSION,"read_only":True,"checked":len(items),
            "would_create":sum(1 for x in items if x.get("status")=="would_create"),
            "commercial_progress":commercial_progress_snapshot(conn),"items":items}
