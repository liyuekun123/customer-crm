"""Bounded autonomous recovery of historical approval-cap follow-up freezes.

Disabled by default. Never generates a draft, calls a Provider, approves or
sends. The CRM orchestrator may enable this only after owner approval of the
production data-recovery rollout. All actual drafting remains in the existing
fact-, reply-, contact-, and approval-gated Task Worker.
"""
from __future__ import annotations

import collections
import datetime as dt
import os
import re
from zoneinfo import ZoneInfo

import approval_budget_service as ABS
from db import now_str
import notification_service as NS
import services as SV


VERSION = "frozen-followup-gradual-recovery-v2"
ENABLE_ENV = "CRM_LANJING_FOLLOWUP_GRADUAL_RECOVERY_ENABLED"
MAX_PER_PASS = 25
REVIEW_REPAIR_LIMIT_PER_DAY = 5
REVIEW_REPAIR_KIND = "worker_review_origin_recovered"
ACTIVE_OUTBOX = ("draft", "awaiting_approval", "approved", "scheduled", "sending")
STOPPED = {"不再开发", "暂停", "停止联系", "排除", "禁联"}
_GRADE_AS_COMPANY = re.compile(r"^\s*(?:AO|UV|HALS|FR)[- ]?[A-Z]?\d{2,5}\s*$", re.I)
_SEO_HEADLINE_AS_COMPANY = re.compile(
    r"\bmanufacturer\s+(?:&|and)\s+supplier\s+in\s+\w+", re.I
)


def daily_recovery_limit(day: str) -> int | None:
    """Temporary catch-up lane, separate from normal on-time follow-ups.

    Owner approved 10/day through Nov 16; 25/day Nov 17-19; thereafter
    remove the historical DAILY limit. Per-pass rate remains bounded.
    """
    if day < "2026-11-17":
        return 10
    if day < "2026-11-20":
        return 25
    return None


def ramp_quality_check(conn) -> dict:
    """Only severe transport/duplicate/freeze regressions pause acceleration.

    Customer relevance still receives the independent identity and sales
    review gates; a research-first decision is not a failure or a send.
    """
    problems = {}
    unauthorized = conn.execute("""SELECT COUNT(*) FROM email_outbox e
        JOIN crm_notifications n
          ON n.dedupe_key='worker-loop-recovered:'||e.task_id
        WHERE n.kind='worker_loop_recovered'
          AND e.status='sent' AND e.created_at>=n.created_at
          AND COALESCE(NULLIF(e.approved_by_user_id,''),
                       NULLIF(e.approved_by,''),'')=''""").fetchone()[0]
    if unauthorized:
        problems["unapproved_followup_sent"] = unauthorized
    duplicated = conn.execute("""SELECT COUNT(*) FROM (
        SELECT e.task_id FROM email_outbox e
        JOIN crm_notifications n
          ON n.dedupe_key='worker-loop-recovered:'||e.task_id
        WHERE n.kind='worker_loop_recovered' AND e.created_at>=n.created_at
          AND e.status IN ('draft','awaiting_approval','approved','scheduled','sending')
        GROUP BY e.task_id HAVING COUNT(*)>1)""").fetchone()[0]
    if duplicated:
        problems["duplicate_recovery_drafts"] = duplicated
    refrozen = conn.execute("""SELECT COUNT(*) FROM tasks t
        JOIN crm_notifications n
          ON n.dedupe_key='worker-loop-recovered:'||t.id
        WHERE n.kind='worker_loop_recovered' AND t.processing_state='loop_frozen'""").fetchone()[0]
    if refrozen:
        problems["new_repeated_worker_freezes"] = refrozen
    return {"ok":not problems,"problems":problems}


def _candidates(conn):
    return [dict(row) for row in conn.execute(
        """SELECT t.id, t.customer_id, t.task_type, t.due_date,
                  c.name AS customer_name, c.status AS customer_status,
                  c.excluded, c.merged_into,
                  (SELECT g.status FROM email_followup_generation g
                    WHERE g.task_id=t.id
                    ORDER BY g.updated_at DESC,g.id DESC LIMIT 1) gen_status,
                   (SELECT g.block_reason FROM email_followup_generation g
                    WHERE g.task_id=t.id
                    ORDER BY g.updated_at DESC,g.id DESC LIMIT 1) gen_reason,
                   (SELECT g.risk_flags_json FROM email_followup_generation g
                    WHERE g.task_id=t.id
                    ORDER BY g.updated_at DESC,g.id DESC LIMIT 1) gen_risks
           FROM tasks t JOIN customers c ON c.id=t.customer_id
           WHERE t.status='open' AND t.processing_state='loop_frozen'
           ORDER BY t.due_date,t.id"""
    ).fetchall()]


def _decision(conn, row: dict) -> str:
    """Conservative triage; task Worker repeats its own live send preflight."""
    if row["task_type"] != "no_reply_followup":
        return "other_frozen_task"
    if row["excluded"] or row["merged_into"] or row["customer_status"] in STOPPED:
        return "restricted_customer"
    name = str(row.get("customer_name") or "").strip()
    if (_GRADE_AS_COMPANY.fullmatch(name)
            or _SEO_HEADLINE_AS_COMPANY.search(name)):
        return "identity_requires_review"
    customer_id = row["customer_id"]
    marks = ",".join("?" for _ in ACTIVE_OUTBOX)
    if conn.execute(
        f"SELECT 1 FROM email_outbox WHERE customer_id=? AND status IN ({marks}) LIMIT 1",
        (customer_id, *ACTIVE_OUTBOX),
    ).fetchone():
        return "existing_email_draft"
    if conn.execute(
        f"SELECT 1 FROM whatsapp_outbox WHERE customer_id=? AND status IN ({marks}) LIMIT 1",
        (customer_id, *ACTIVE_OUTBOX),
    ).fetchone():
        return "existing_whatsapp_draft"
    sent = conn.execute(
        """SELECT sent_at FROM email_outbox
           WHERE customer_id=? AND status='sent'
             AND smtp_message_id IS NOT NULL AND sent_at IS NOT NULL
           ORDER BY sent_at DESC,id DESC LIMIT 1""",
        (customer_id,),
    ).fetchone()
    if not sent:
        return "unverified_sent_history"
    # A follow-up due before the latest verified send is stale; the old
    # capacity freeze must not revive an already superseded outreach task.
    if row.get("due_date") and sent["sent_at"] >= row["due_date"]:
        return "newer_outbound_since_due"
    if conn.execute(
        """SELECT 1 FROM events WHERE customer_id=? AND direction='in'
             AND channel IN ('email','wa','whatsapp')
             AND occurred_at_bj>? LIMIT 1""",
        (customer_id, sent["sent_at"]),
    ).fetchone():
        return "inbound_since_last_send"
    if str(row.get("gen_status") or "") == "needs_review":
        if row.get("gen_risks") == '["missing_china_origin"]':
            return "obsolete_origin_only_review"
        return "needs_evidence_review"
    if (
        str(row.get("gen_status") or "") == "blocked"
        and str(row.get("gen_reason") or "").startswith("approval_cap_reached:")
    ):
        return "capacity_recovery_ready"
    return "unclassified_frozen_state"


def preview(conn) -> dict:
    """Read-only, complete triage of all frozen Tasks, without Provider calls."""
    counts = collections.Counter()
    next_actions = collections.Counter()
    candidates: list[dict] = []
    per_task: list[dict] = []
    for row in _candidates(conn):
        decision = _decision(conn, row)
        counts[decision] += 1
        if decision in ("capacity_recovery_ready", "obsolete_origin_only_review"):
            action = "live_ai_value_check_then_draft_or_contact_research"
        elif decision == "needs_evidence_review":
            action = "repair_real_thread_or_factual_evidence"
        elif decision in ("existing_email_draft", "existing_whatsapp_draft"):
            action = "await_existing_draft_review"
        elif decision in ("restricted_customer", "inbound_since_last_send"):
            action = "do_not_auto_followup"
        elif decision in ("unverified_sent_history", "identity_requires_review"):
            action = "research_contact_and_sent_history"
        else:
            action = "diagnose_or_low_frequency_review"
        next_actions[action] += 1
        per_task.append({"task_id": row["id"], "customer_id": row["customer_id"],
                         "technical_reason": decision, "next_action": action})
        if decision == "capacity_recovery_ready":
            candidates.append({"task_id": row["id"], "customer_id": row["customer_id"]})
    return {
        "version": VERSION,
        "read_only": True,
        "frozen_total": sum(counts.values()),
        "counts": dict(counts),
        "next_actions": dict(next_actions),
        "per_task": per_task,
        "capacity_candidates": candidates,
        "does_not_generate_or_send": True,
    }


def recover_legacy_review_holds(conn, *, now: dt.datetime | None = None) -> dict:
    """Gradually retry a sole obsolete keyword gate; never approve or send.

    This is independent of the historic capacity-recovery daily quota. No
    genuine factual, recipient, identity, thread or unsubscribe hold qualifies.
    """
    if os.getenv(ENABLE_ENV, "0") != "1":
        return {"enabled": False, "recovered": 0}
    now = now or dt.datetime.now(ZoneInfo("Asia/Shanghai"))
    if now.tzinfo is not None:
        now = now.astimezone(ZoneInfo("Asia/Shanghai"))
    today = now.strftime("%Y-%m-%d")
    already = conn.execute(
        "SELECT COUNT(*) FROM crm_notifications WHERE kind=? "
        "AND substr(created_at,1,10)=?", (REVIEW_REPAIR_KIND, today),
    ).fetchone()[0]
    slots = max(0, REVIEW_REPAIR_LIMIT_PER_DAY - int(already or 0))
    recovered = []
    for row in _candidates(conn):
        if len(recovered) >= slots:
            break
        if _decision(conn, row) != "obsolete_origin_only_review":
            continue
        changed = conn.execute(
            """UPDATE tasks SET processing_state='idle',next_worker_at=NULL,
                   claimed_by=NULL,claimed_at=NULL,lease_until=NULL,updated_at=?
               WHERE id=? AND status='open' AND processing_state='loop_frozen'""",
            (now_str(), row["id"]),
        ).rowcount
        if changed != 1:
            continue
        SV.log_change(
            conn, "tasks", row["id"], "processing_state", "loop_frozen", "idle",
            reason="obsolete missing_china_origin lexical hold removed; "
                   "fresh follow-up generation must recheck every live gate",
            actor="worker_orchestrator",
        )
        NS.upsert_notification(
            conn, dedupe_key="worker-review-origin-recovered:" + row["id"],
            kind=REVIEW_REPAIR_KIND, severity="info",
            title="旧关键词误拦截跟进已恢复核验",
            body="仅移除旧文字关键词造成的停滞；重新由 Worker 进行事实和联系人核验，"
                 "新草稿仍须人工审批，未发送邮件。",
            customer_id=row["customer_id"],
        )
        recovered.append(row["id"])
    return {"enabled": True, "recovered": len(recovered), "task_ids": recovered,
            "daily_limit": REVIEW_REPAIR_LIMIT_PER_DAY,
            "approved": False, "scheduled": False, "sent": False}


def autonomous_recover(conn, *, now: dt.datetime | None = None) -> dict:
    """Owner-approved staged recovery of verified historical capacity freezes.

    The dedicated environment flag defaults off so deploying a code fix
    never silently starts a production mass migration. Once enabled, this
    function is called by the existing orchestrator and remains bounded
    across subsequent 5-minute cycles, restarts and overlapping runs.
    """
    if os.getenv(ENABLE_ENV, "0") != "1":
        return {"version": VERSION, "enabled": False, "recovered": 0}

    now = now or dt.datetime.now(ZoneInfo("Asia/Shanghai"))
    if now.tzinfo is not None:
        now = now.astimezone(ZoneInfo("Asia/Shanghai"))
    today = now.strftime("%Y-%m-%d")
    daily_limit = daily_recovery_limit(today)
    health = ramp_quality_check(conn) if today >= "2026-11-17" else {"ok": True}
    if not health["ok"]:
        # Keep the observation limit until the cause is fixed. No automatic
        # ramp-up on a calendar date after a confirmed serious regression.
        daily_limit = 10
    already = conn.execute(
        """SELECT COUNT(*) FROM crm_notifications
           WHERE kind='worker_loop_recovered' AND substr(created_at,1,10)=?""",
        (today,),
    ).fetchone()[0]
    remaining = (max(0, daily_limit - int(already or 0))
                 if daily_limit is not None else MAX_PER_PASS)
    if not remaining:
        return {
            "version": VERSION, "enabled": True, "daily_limit": daily_limit,
            "recovered": 0, "reason": "daily_recovery_limit_reached",
            "ramp_quality": health,
        }

    restored = []
    used_customers: set[str] = set()
    for row in _candidates(conn):
        if len(restored) >= min(remaining, MAX_PER_PASS):
            break
        if row["customer_id"] in used_customers:
            continue
        if _decision(conn, row) != "capacity_recovery_ready":
            continue
        used_customers.add(row["customer_id"])
        capacity_available = ABS.check(conn, "email",customer_id=row["customer_id"])["allowed"]
        new_state = "idle" if capacity_available else "awaiting_capacity"
        changed = conn.execute(
            """UPDATE tasks SET processing_state=?,next_worker_at=NULL,
                   claimed_by=NULL,claimed_at=NULL,lease_until=NULL,updated_at=?
               WHERE id=? AND status='open' AND processing_state='loop_frozen'""",
            (new_state, now_str(), row["id"]),
        ).rowcount
        if changed != 1:
            continue
        SV.log_change(
            conn, "tasks", row["id"], "processing_state", "loop_frozen", new_state,
            reason=VERSION + ": restored after verified approval-cap deadlock; "
                   "existing Worker must recheck current reply, contact, DNC, "
                   "thread and approval gates before any new draft",
            actor="worker_orchestrator",
        )
        NS.resolve_notification(
            conn, "worker-transition-loop:" + row["id"] + ":would_prepare_followup_draft"
        )
        NS.upsert_notification(
            conn,
            dedupe_key="worker-loop-recovered:" + row["id"],
            kind="worker_loop_recovered",
            severity="info",
            title="无回复跟进已恢复自动核验",
            body="已解除历史容量误冻结，仅重新进入人工审批前的 Worker 核验队列；未生成或发送消息。",
            customer_id=row["customer_id"],
        )
        restored.append({"task_id": row["id"], "state": new_state})
    return {
        "version": VERSION, "enabled": True, "daily_limit": daily_limit,
        "per_pass_limit": MAX_PER_PASS,
        "ramp_quality": health,
        "recovered": len(restored), "items": restored,
        "approved": False, "scheduled": False, "sent": False,
    }
