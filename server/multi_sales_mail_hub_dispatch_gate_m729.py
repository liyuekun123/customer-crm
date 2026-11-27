"""M729 final *read-only* dispatch snapshot for a frozen fictional message.

Combines signed MIME-byte identity, genuine approved CRM content/attachment
receipts, immutable per-account queued job, recipient-local dispatch hours,
actual due time, and an existing-attempt replay fence. The snapshot is
NOT a durable reservation, so it NEVER authorizes a physical SMTP send.

Only temporary example.test fixtures are supported. No Keychain, networking,
SMTP, IMAP, queue creation, CRM mutation or background worker scheduling.
Actual SMTP commissioning still needs a separately authorized atomic bridge
across formal CRM and physical per-account durable state.
"""
from __future__ import annotations

import datetime as dt
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from zoneinfo import ZoneInfo

import email_local_hours_policy as HOURS
import multi_sales_mail_hub_boundary_m667 as BOUNDARY
import multi_sales_mail_hub_presend_m665 as PRESEND
import multi_sales_mail_hub_runtime_m659 as RUNTIME

MAX_LATE_SECONDS=45*60
BJ=ZoneInfo("Asia/Shanghai")


class DispatchGateError(ValueError):
    pass


def _clock(ref:dt.datetime)->dt.datetime:
    if (not isinstance(ref,dt.datetime) or ref.tzinfo is None
            or ref.utcoffset() is None):
        raise DispatchGateError("Timezone-aware send instant required")
    return ref.astimezone(BJ)


def _due(when:str,now:dt.datetime)->int:
    try:
        if not isinstance(when,str) or len(when)>45:
            raise ValueError("Invalid frozen schedule")
        scheduled=dt.datetime.fromisoformat(when.replace("T"," "))
        if scheduled.tzinfo is not None:
            raise ValueError("Frozen schedule must be Beijing wall time")
        scheduled=scheduled.replace(tzinfo=BJ)
    except (ValueError,TypeError,OverflowError) as exc:
        raise DispatchGateError("Frozen schedule invalid") from exc
    delta=(now-scheduled).total_seconds()
    if delta<0:
        raise DispatchGateError("Email is not yet due")
    if delta>MAX_LATE_SECONDS:
        raise DispatchGateError("Scheduled delivery too stale for no-reapproval send")
    return int(delta)


def _current_local_hours(crm:sqlite3.Connection,email_id:str,
                         account_id:str,owner:str,
                         now:dt.datetime,scheduled:str)->dict:
    rows=crm.execute(
        """SELECT e.*,c.country AS customer_country,c.tz AS customer_tz
           FROM email_outbox e JOIN customers c ON c.id=e.customer_id
           WHERE e.id=? AND e.mailbox_account_id=?
             AND e.sales_owner_user_id=?""",
        (email_id,account_id,owner)).fetchall()
    if len(rows)!=1:
        raise DispatchGateError("Current owner or approved customer missing")
    row=dict(rows[0])
    if (row.get("send_at_beijing")!=scheduled
            or row.get("approval_status")!="approved"
            or row.get("status") not in ("scheduled","approved")
            or row.get("sent_at") or row.get("smtp_message_id")
            or row.get("email_mcp_msgid")):
        raise DispatchGateError("Frozen schedule or final delivery status changed")
    if HOURS.plan_errors(crm,row,"dispatch",ref=now):
        raise DispatchGateError("Frozen local sending window no longer valid")
    if not HOURS.is_development(row):
        return {"current_local_business_hours_proven":False,
                "customer_reply_exemption":True}
    if HOURS.owner_manual_time(row):
        return {"current_local_business_hours_proven":False,
                "customer_reply_exemption":False,
                "owner_manual_beijing_time_confirmed":True}
    zone=HOURS.SV.tz_for(row["customer_country"],row["customer_tz"])
    if not zone:
        raise DispatchGateError("Recipient-local timezone unavailable")
    local=now.astimezone(ZoneInfo(zone))
    earliest=dt.time(*HOURS.SV.EMAIL_LOCAL_HHMM)
    latest=dt.time(*HOURS.SV.EMAIL_LATEST_LOCAL_HHMM)
    if (local.weekday() not in HOURS.SV.WORK_WEEKDAYS
            or local.time()<earliest or local.time()>latest):
        raise DispatchGateError("Current customer-local working hours have ended")
    return {"current_local_business_hours_proven":True,
            "customer_reply_exemption":False}


def _attempt_fence(queue:sqlite3.Connection,spec,email_id:str):
    # Current m664 queued state is not sufficient: a previous call might
    # already have an immutable attempt record (possibly for another slot).
    # Never treat the absence of an SMTP receipt as proof of no submission.
    has_table=queue.execute(
        """SELECT COUNT(*) FROM sqlite_master WHERE type='table'
           AND name='m667_submission_attempts'"""
    ).fetchone()[0]
    if has_table:
        attempts=queue.execute(
            """SELECT slot,account_id,owner_user_id,state
               FROM m667_submission_attempts WHERE email_id=? LIMIT 2""",
            (email_id,)).fetchall()
        if attempts:
            raise DispatchGateError("Prior SMTP attempt requires reconciliation")
    jobs=queue.execute(
        """SELECT slot,account_id,owner_user_id,state
           FROM m664_offline_handoffs WHERE email_id=? LIMIT 2""",
        (email_id,)).fetchall()
    if len(jobs)!=1 or jobs[0]!=(spec.slot,spec.account_id,
                                  spec.owner_user_id,"queued"):
        raise DispatchGateError("Private queue is not unique and queued")


def inspect_fictional_presend(crm_db:Path,spec:RUNTIME.RuntimeSpec,
                             assertion:dict,encoded_mime:str,
                             envelope_from:str,envelope_to:list[str],
                             *,now_beijing:dt.datetime)->dict:
    """True proof means snapshot consistency, NEVER SMTP permission."""
    try:
        BOUNDARY._synthetic_only(spec,crm_db)
        now=_clock(now_beijing)
        message,raw=BOUNDARY.parse_fictional_mime(encoded_mime)
        claim=BOUNDARY.verify_signed_mime(spec,assertion,raw)
        email_id=claim["email_id"]
        frozen_hash=claim["approved_hash"]
        if (not isinstance(email_id,str)
                or not email_id.startswith("EML-FICT-")
                or not isinstance(frozen_hash,str)
                or not re.fullmatch(r"[a-f0-9]{64}",frozen_hash)):
            raise DispatchGateError("Invalid signed fictional CRM approval")
        due_seconds=_due(claim["send_at_beijing"],now)
        physical=PRESEND.check_physical_message(
            crm_db,spec.queue_path,spec,email_id,frozen_hash,
            message,envelope_from,envelope_to,dispatch_ref=now)
        if physical.get("physical_mime_equal") is not True:
            raise DispatchGateError("Frozen MIME byte proof incomplete")
        # A second fresh formal read catches ordinary revocation/edit
        # races; this still is not an atomic SMTP send grant.
        with closing(sqlite3.connect(
                Path(crm_db).resolve().as_uri()+"?mode=ro",
                uri=True,timeout=5)) as crm:
            crm.row_factory=sqlite3.Row
            crm.execute("PRAGMA query_only=ON")
            local=_current_local_hours(
                crm,email_id,spec.account_id,spec.owner_user_id,now,
                claim["send_at_beijing"])
        with closing(sqlite3.connect(
                spec.queue_path.resolve().as_uri()+"?mode=ro",
                uri=True,timeout=5)) as queue:
            queue.execute("PRAGMA query_only=ON")
            _attempt_fence(queue,spec,email_id)
    except (BOUNDARY.BoundaryIsolationError,PRESEND.PhysicalProofError,
            RUNTIME.RuntimeIsolationError,sqlite3.Error,OSError,
            ValueError,TypeError,KeyError) as exc:
        raise DispatchGateError("Final read-only dispatch evidence rejected") from exc
    return {
        "ok":True,"account_id":spec.account_id,
        "frozen_human_approval_revalidated":True,
        "recipient_and_mime_exact":True,
        "attachment_binary_receipts_verified":True,
        "customer_do_not_contact_and_thread_checked":True,
        "recipient_schedule_is_due":True,
        "seconds_after_due":due_seconds,
        **local,
        "duplicate_attempt_absent_at_snapshot":True,
        "durable_queue_state":"queued",
        "cross_db_atomic_reservation_completed":False,
        "delivery_confirmed":False,
        "smtp_attempted":False,"smtp_messages_sent":0,
        "keychain_secrets_read":False,"real_mail_transport_enabled":False,
        "safe_to_auto_retry":False,"can_send":False,
    }


def reject_live_smtp(*_args,**_kwargs):
    raise DispatchGateError("M729 is a no-send snapshot, not a transport")


def reserve_fictional_one_shot(
        crm_db:Path,spec:RUNTIME.RuntimeSpec,assertion:dict,
        encoded_mime:str,envelope_from:str,envelope_to:list[str],
        *,now_beijing:dt.datetime,after_commit=None)->dict:
    """Exercise due-window -> durable CAS, but with NO SMTP send primitive.

    This modifies only a disposable example.test SQLite fixture. A prior
    successful preflight is not a grant. Approval is revalidated again
    while holding the synthetic private queue CAS lock, then the immutable
    attempt is permanently classified as delivery_unknown. It must not be
    retried on a crash after commit.
    """
    now=_clock(now_beijing)
    proof=inspect_fictional_presend(
        crm_db,spec,assertion,encoded_mime,envelope_from,envelope_to,
        now_beijing=now)
    if (proof["ok"] is not True or proof["can_send"] is not False
            or proof["cross_db_atomic_reservation_completed"] is not False):
        raise DispatchGateError("Preflight cannot authorize SMTP")
    try:
        reserved=BOUNDARY.simulate_boundary(
            spec,crm_db,assertion,encoded_mime,envelope_from,envelope_to,
            dispatch_ref=now,after_commit=after_commit)
    except (BOUNDARY.BoundaryIsolationError,OSError,sqlite3.Error) as exc:
        raise DispatchGateError("Synthetic one-shot reservation refused") from exc
    if (reserved.get("state")!="delivery_unknown"
            or reserved.get("can_send") is not False
            or reserved.get("smtp_called") is not False
            or reserved.get("retry_allowed") is not False):
        raise DispatchGateError("Test-only reservation violated no-send contract")
    return {
        "ok":True,"account_id":spec.account_id,
        "state":"delivery_unknown","durable_synthetic_cas":True,
        "manual_reconcile_if_crashed":True,
        "retry_allowed":False,"delivery_confirmed":False,
        "smtp_messages_sent":0,"can_send":False,
    }
