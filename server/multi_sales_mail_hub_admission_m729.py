"""M729 future SMTP *admission evidence*, never a sending permission.

For real Alex/Iris accounts this audits owner, current transport, disabled
state, historical one-shot/unknown delivery and legacy queue, without opening
any customer's message body, credentials, or SMTP/IMAP connection.

For disposable example.test accounts, the deeper rehearsal verifies an
already-signed MIME blob, binary attachments, frozen human approval,
recipient-local *actual execution instant*, two queue collision checks and
one-shot attempt status. Even a valid proof returns can_send=False: physical
SMTP and cross-SQLite atomic submit are NOT commissioned in M729.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from zoneinfo import ZoneInfo

import email_local_hours_policy as HOURS
import multi_sales_mail_hub_boundary_m667 as BOUNDARY
import multi_sales_mail_hub_outbound_m723 as OUTBOUND
import multi_sales_mail_hub_presend_m665 as PRESEND
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_smtp_contract_m728 as SMTP

BEIJING=ZoneInfo("Asia/Shanghai")
MAX_DELAY=dt.timedelta(minutes=60)


class AdmissionError(ValueError):
    pass


def _readonly_db(path:Path)->sqlite3.Connection:
    if path.is_symlink() or not path.is_file():
        raise AdmissionError("Required evidence file unavailable")
    con=sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)
    con.row_factory=sqlite3.Row
    con.execute("PRAGMA query_only=ON")
    return con


def inspect_account_readonly(database:Path,runtime_root:Path,
                             actor:str,account_id:str,*,physical_map=None):
    """Actual user-account migration status; no individual customer fields.

    The current 4192 outbound sender may be active even when the channel
    account's 'enabled' field is false. Report this mismatch as a BLOCKER,
    not as authorization to change that flag or assume the legacy service
    used this same database policy.
    """
    try:
        identity=SMTP.inspect_one_readonly(
            database,runtime_root,actor,account_id,
            physical_map=physical_map)
        queue=OUTBOUND.inspect_readonly(
            database,actor,account_id,runtime_root,
            queue_map=physical_map)
    except (SMTP.SMTPContractError,OUTBOUND.OutboundAuditError) as exc:
        raise AdmissionError("Formal mailbox or legacy queue is not trusted") from exc
    old=queue["physical_queue"]
    formal=queue["crm_outbox"]
    hist=queue["historical_exact_reconciliation"]
    reasons=set(queue["migration_blockers"])
    reasons.update(identity["real_sender_release_blockers"])
    if not identity["formal_mailbox_enabled"]:
        reasons.add("formal_mailbox_disabled_new_worker_denied")
    if old["in_flight_count"]:
        reasons.add("legacy_queue_has_active_jobs")
    if old["unknown_status_count"]:
        reasons.add("legacy_queue_unknown_status")
    if formal["legacy_unbound_delivery_unconfirmed_count"]:
        reasons.add("legacy_formal_delivery_unconfirmed_no_replay")
    if hist.get("ok") is not True:
        reasons.add("historical_sent_receipt_proof_unavailable")
    elif hist.get("exact_sent_evidence_count",0)<hist.get("physical_sent_count",0):
        reasons.add("unproven_legacy_sent_no_auto_replay")
    if identity["isolated_queue_state"]!="disabled_empty":
        reasons.add("new_private_queue_not_provisioned")
    # A private disabled-empty queue is NOT yet a dispatchable queue.
    reasons.update((
        "human_approval_and_frozen_mime_not_live_certified",
        "recipient_actual_local_hours_not_live_certified",
        "independent_smtp_keychain_auth_not_certified",
        "cross_ledger_atomic_submit_not_live_certified",
        "unknown_smtp_delivery_must_never_auto_retry",
    ))
    return {
        "ok":True,"account_id":account_id,
        "original_physical_port":identity["original_physical_port"],
        "formal_mailbox_enabled":identity["formal_mailbox_enabled"],
        "isolated_queue_state":identity["isolated_queue_state"],
        "physical_queue_jobs":old["record_count"],
        "legacy_active_jobs":old["in_flight_count"],
        "legacy_sent":old["terminal_status_counts"]["sent"],
        "legacy_sent_strictly_matched":
            hist.get("exact_sent_evidence_count",0),
        "legacy_formal_delivery_unconfirmed":
            formal["legacy_unbound_delivery_unconfirmed_count"],
        "legacy_sent_unproven":max(
            0,hist.get("physical_sent_count",0)-
                hist.get("exact_sent_evidence_count",0)),
        "migration_blockers":sorted(reasons),
        "mail_secrets_read":False,"message_bodies_read":False,
        "mime_attachments_read":False,"smtp_connections":0,
        "smtp_messages_sent":0,"imap_requests":0,
        "production_database_writes":0,"legacy_queue_writes":0,
        "approved_for_migration":False,
        "ready_to_retire_4192":False,"can_send":False,
    }


def _fictional_path(path:Path)->Path:
    if not isinstance(path,Path) or path.is_symlink():
        raise AdmissionError("Fictional evidence path invalid")
    result=path.resolve()
    if Path(tempfile.gettempdir()).resolve() not in result.parents:
        raise AdmissionError("Only disposable example.test fixtures")
    return result


def _legacy_external_count(legacy:Path,email_id:str)->int:
    try:
        with closing(_readonly_db(legacy)) as c:
            # Never infer a missing table or schema is an empty old queue.
            names={r["name"] for r in c.execute("PRAGMA table_info(outbox)")}
            if not {"external_id","status"}.issubset(names):
                raise AdmissionError("Legacy queue proof schema unavailable")
            return int(c.execute(
                "SELECT COUNT(*) FROM outbox WHERE external_id=?",
                (email_id,)).fetchone()[0])
    except (OSError,sqlite3.Error) as exc:
        raise AdmissionError("Legacy duplicate proof unavailable") from exc


def inspect_fictional_mime_at_dispatch(
        spec:RUNTIME.RuntimeSpec,
        crm_path:Path,
        assertion:dict,encoded_mime:str,
        envelope_from:str,envelope_to:list[str],
        *,legacy_queue:Path,dispatch_at:dt.datetime)->dict:
    """Full offline pre-SMTP validation with a REAL execution-time clock.

    No send: no Keychain, network, mailbox, customer or queue mutation.
    Checking before a future SMTP commit is not an atomic reservation.
    M667's synthetic CAS exercise is tested separately; the real send
    boundary is intentionally hard-disabled until actual migration.
    """
    if (os.environ.get("CRM_TEST_MODE")!="1"
            or not isinstance(spec,RUNTIME.RuntimeSpec)
            or not spec.sender.endswith("@example.test")
            or not isinstance(dispatch_at,dt.datetime)
            or dispatch_at.tzinfo is None):
        raise AdmissionError("Real SMTP admission is not commissioned")
    _fictional_path(Path(crm_path))
    _fictional_path(spec.queue_path)
    old_queue=_fictional_path(Path(legacy_queue))
    if (old_queue==spec.queue_path.resolve()
            or old_queue==Path(crm_path).resolve()):
        raise AdmissionError("Old and new queue evidence must be separated")
    try:
        message,raw=BOUNDARY.parse_fictional_mime(encoded_mime)
        claim=BOUNDARY.verify_signed_mime(spec,assertion,raw)
        email_id=claim["email_id"]
        with closing(_readonly_db(Path(crm_path))) as crm:
            row=crm.execute(
                """SELECT * FROM email_outbox WHERE id=?""",(email_id,)).fetchone()
            if row is None:
                raise AdmissionError("Frozen approval is unavailable")
            manual_slot=HOURS.owner_manual_time(dict(row))
            due=dt.datetime.fromisoformat(
                str(row["send_at_beijing"]).replace("T"," ")
            ).replace(tzinfo=BEIJING)
            current=dispatch_at.astimezone(BEIJING)
            if not due<=current<=due+MAX_DELAY:
                raise AdmissionError("Email is not due or dispatch is stale")
            if not manual_slot:
                customer=crm.execute(
                    "SELECT country,tz FROM customers WHERE id=?",
                    (row["customer_id"],)).fetchone()
                if customer is None:
                    raise AdmissionError("Customer local work-time evidence absent")
                zone=HOURS.SV.tz_for(customer["country"],customer["tz"])
                if not zone:
                    raise AdmissionError("Customer time zone is unproven")
                now_local=current.astimezone(ZoneInfo(zone))
                if (now_local.weekday() not in HOURS.SV.WORK_WEEKDAYS
                        or not (
                            dt.time(*HOURS.SV.EMAIL_LOCAL_HHMM)
                            <=now_local.time()
                            <=dt.time(*HOURS.SV.EMAIL_LATEST_LOCAL_HHMM))):
                    raise AdmissionError("Actual delivery instant outside customer hours")
        if _legacy_external_count(old_queue,email_id):
            raise AdmissionError("Legacy physical queue already owns this ID")
        existing=BOUNDARY.status_readonly(spec,email_id)
        if existing["state"]!="no_attempt_recorded":
            raise AdmissionError("SMTP attempt is already reserved or unknown")
        proof=PRESEND.check_physical_message(
            crm_path,spec.queue_path,spec,email_id,claim["approved_hash"],
            message,envelope_from,envelope_to,dispatch_ref=dispatch_at)
        if (not proof["physical_mime_equal"]
                or proof["can_send"] is not False):
            raise AdmissionError("Frozen binary MIME does not match approval")
        # Revisit collision and submission evidence after the potentially
        # expensive binary-attachment verification; still no send grant.
        if (_legacy_external_count(old_queue,email_id)
                or BOUNDARY.status_readonly(spec,email_id)[
                    "state"]!="no_attempt_recorded"):
            raise AdmissionError("Submission identity changed during preflight")
        return {
            "ok":True,"evidence_only":True,
            "current_owner_approval_verified":True,
            "frozen_subject_recipients_and_thread_verified":True,
            "attachment_binary_and_mime_verified":True,
            "local_send_window_at_actual_time_verified":True,
            "legacy_queue_duplicate":False,
            "prior_submission_attempt_recorded":False,
            "future_queue_revision":proof["durable_revision"],
            "mime_sha256":hashlib.sha256(raw).hexdigest(),
            "two_ledger_atomic_reservation_committed":False,
            "physical_smtp_available":False,"credential_loaded":False,
            "safe_to_auto_retry":False,
            "smtp_messages_sent":0,"queue_writes":0,"can_send":False,
        }
    except (BOUNDARY.BoundaryIsolationError,
            PRESEND.PhysicalProofError,sqlite3.Error,
            OSError,ValueError,TypeError) as exc:
        raise AdmissionError("Immutable pre-send proof rejected") from exc


def forbid_live_send(*_args,**_kwargs):
    raise AdmissionError("M729 is a pre-send proof, not an SMTP sender")
