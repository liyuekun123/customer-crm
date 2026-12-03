"""Read-only daily Lanjing intake-to-draft and retained-follow-up yield.

Counts are attributed to a Beijing-date cohort where possible. A successful
Worker cycle is not a draft, and a draft is never evidence of SMTP delivery.
All source records remain authoritative; this monitor cannot trigger outreach.
"""
from __future__ import annotations

import collections
import datetime as dt
from zoneinfo import ZoneInfo

import frozen_followup_recovery_service as FROZEN
import lanjing_intake_progress_service as PROGRESS

VERSION = "lanjing-outreach-funnel-v1"
BJ = ZoneInfo("Asia/Shanghai")


def _count(conn, sql, params=()):
    return int(conn.execute(sql, params).fetchone()[0] or 0)


def _reason(stage, error):
    raw = str(error or "").strip()
    if stage == "category_evidence_waiting" or raw in (
            "company_category_not_established",
            "insufficient_verified_business_category"):
        return "missing_official_business_category"
    if "contact" in raw or stage in (
            "contact_research_pending", "evidence_insufficient_no_contact",
            "auto_deferred_no_contact"):
        return "contact_evidence_missing"
    if "domain" in raw or stage in (
            "domain_research_pending", "evidence_insufficient_no_domain",
            "auto_deferred_no_domain"):
        return "company_domain_unverified"
    if "mx" in raw.lower() or "email" in raw.lower():
        return "recipient_email_unverified"
    if "approval_cap" in raw:
        return "approval_capacity"
    if "provider" in raw or "copy_generation" in raw:
        return "provider_or_copy_gate"
    if "restriction" in raw or "conflict" in raw or "duplicate" in raw:
        return "identity_or_compliance_conflict"
    if stage == "needs_human":
        return "genuine_review_or_legacy_hold"
    return stage or "unclassified"


def snapshot(conn, *, now=None, cohort_day=None, sample_limit=20):
    """Build a bounded factual report from CRM, with no Provider/network calls."""
    now = now or dt.datetime.now(BJ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=BJ)
    else:
        now = now.astimezone(BJ)
    day = cohort_day or now.strftime("%Y-%m-%d")
    # Do not permit arbitrary SQL or a nonsensical date in a read endpoint.
    if dt.date.fromisoformat(day).isoformat() != day:
        raise ValueError("cohort_day must be YYYY-MM-DD")
    next_day = (dt.date.fromisoformat(day) + dt.timedelta(days=1)).isoformat()
    window = (day + " 00:00:00", next_day + " 00:00:00")
    sample_limit = max(1, min(int(sample_limit), 50))
    items = [
        dict(row) for row in conn.execute(
            """SELECT i.id,i.customer_id,i.source,i.status,i.created_at,
                      j.status AS research_status,t.stage AS trial_stage,
                      t.last_error AS trial_error,t.updated_at AS trial_updated,
                      t.outbox_id
                 FROM crm_customer_intake i
                 LEFT JOIN crm_intake_research_jobs j
                   ON j.intake_id=i.id
                 LEFT JOIN crm_intake_trial_jobs t
                   ON t.customer_id=i.customer_id
                WHERE i.created_at>=? AND i.created_at<?
                  AND i.status='created_hold'
                ORDER BY i.created_at,i.id""", window,
        ).fetchall()
    ]
    ids = sorted({x["customer_id"] for x in items if x["customer_id"]})
    by_customer = {cid: PROGRESS.project(conn, cid) for cid in ids}
    research_done = 0
    official_business_evidence = 0
    eligible = 0
    generated = 0
    waiting = 0
    produced = 0
    reasons = collections.Counter()
    samples = []
    for cid in ids:
        rows = [x for x in items if x["customer_id"] == cid]
        row = rows[-1]
        progress = by_customer.get(cid) or {}
        if any(x["research_status"] == "done" for x in rows):
            research_done += 1
        stages = progress.get("stages") or []
        qualification = bool(len(stages) >= 3 and
                             all(s.get("done") for s in stages[:3]))
        if qualification:
            official_business_evidence += 1
        if (progress.get("trial_first_touch_research_checks_passed")
                or progress.get("trial_ready_for_review")
                or (row.get("outbox_id") and
                    row.get("trial_stage") == "awaiting_approval")):
            eligible += 1
        provider_success = _count(
            conn, """SELECT COUNT(*) FROM provider_call_audit
                WHERE customer_id=? AND task_name='generate_initial_outreach_v1'
                  AND status='success'""", (cid,),
        )
        if provider_success:
            generated += 1
        outbox = conn.execute(
            """SELECT id,status,created_at FROM email_outbox WHERE customer_id=?
                 ORDER BY created_at DESC,id DESC LIMIT 1""", (cid,),
        ).fetchone()
        if (outbox and outbox["created_at"] >= row["created_at"]):
            produced += 1
        if outbox and outbox["status"] == "awaiting_approval":
            waiting += 1
        if not outbox or outbox["status"] != "awaiting_approval":
            reason = _reason(row.get("trial_stage"), row.get("trial_error"))
            reasons[reason] += 1
            if len(samples) < sample_limit:
                samples.append({"customer_id": cid, "stage": row.get("trial_stage"),
                                "reason": reason})

    # Activity in the calendar day may originate in *older* cohorts; report it
    # separately instead of confusing it with today's freshly imported leads.
    daily_calls = _count(conn, """SELECT COUNT(*) FROM provider_call_audit
        WHERE task_name='generate_initial_outreach_v1'
          AND started_at>=? AND started_at<?""", window)
    daily_success = _count(conn, """SELECT COUNT(*) FROM provider_call_audit
        WHERE task_name='generate_initial_outreach_v1'
          AND status='success' AND started_at>=? AND started_at<?""", window)
    daily_outboxes = _count(conn, """SELECT COUNT(*) FROM email_outbox
        WHERE created_at>=? AND created_at<?""",
        window)
    # All still-stuck intake jobs older than 24h, independently of import day.
    stale_cutoff = (now - dt.timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    stuck = conn.execute(
        """SELECT t.stage,t.last_error,COUNT(*) AS n
             FROM crm_intake_trial_jobs t JOIN customers c ON c.id=t.customer_id
            WHERE t.outbox_id IS NULL AND t.updated_at<?
              AND c.source_primary='Customer Intake' AND COALESCE(c.merged_into,'')=''
              AND t.stage NOT IN ('awaiting_approval','completed')
            GROUP BY t.stage,t.last_error""", (stale_cutoff,),
    ).fetchall()
    stale_reasons = collections.Counter()
    for row in stuck:
        stale_reasons[_reason(row["stage"], row["last_error"])] += row["n"]

    frozen = FROZEN.preview(conn)
    followup = {
        "frozen_total": frozen["frozen_total"],
        "frozen_by_next_action": frozen["counts"],
        "frozen_action_counts": frozen["next_actions"],
        "frozen_per_task_triage": frozen["per_task"],
        "pending_evidence_review": _count(
            conn, """SELECT COUNT(*) FROM email_followup_generation
                WHERE status='needs_review'"""),
        "contact_research_open": _count(
            conn, """SELECT COUNT(*) FROM tasks WHERE status='open'
                AND task_type='contact_research'"""),
        "drafts_awaiting_approval": _count(
            conn, """SELECT COUNT(*) FROM email_outbox
                WHERE task_id IN (SELECT id FROM tasks
                                  WHERE task_type='no_reply_followup')
                  AND status='awaiting_approval'"""),
        "drafts_created_on_day": _count(
            conn, """SELECT COUNT(*) FROM email_outbox
                WHERE task_id IN (SELECT id FROM tasks
                                  WHERE task_type='no_reply_followup')
                  AND created_at>=? AND created_at<?""", window),
    }
    return {
        "ok": True, "version": VERSION, "read_only": True,
        "timezone": "Asia/Shanghai", "cohort_day": day,
        "counts": {
            "imported": len(ids), "research_completed": research_done,
            "official_business_evidence_completed": official_business_evidence,
            "eligible_for_draft_research": eligible,
            "ai_initial_copy_success_for_cohort": generated,
            "cohort_email_drafts_created": produced,
            "cohort_drafts_awaiting_approval": waiting,
            "ai_initial_calls_on_day": daily_calls,
            "ai_initial_success_on_day": daily_success,
            "all_email_outboxes_created_on_day": daily_outboxes,
            "intake_stalled_more_than_24h": sum(stale_reasons.values()),
        },
        "intake_no_draft_reasons": dict(reasons),
        "intake_no_draft_samples": samples,
        "stalled_more_than_24h_by_reason": dict(stale_reasons),
        "retained_followup": followup,
        # Separate today's new-customer gap from overall worker zero-yield:
        # an older account's follow-up must not conceal ten untouched imports.
        "no_draft_alert": len(ids) > 0 and produced == 0,
        "overall_zero_output_alert": daily_outboxes == 0,
        "worker_success_is_not_business_output": True,
        "approved": False, "sent": False,
    }
