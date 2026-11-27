"""M6-69 fictional SMTP phase evidence, isolated from real mail.

Only records SCRIPTED events against an existing frozen CRM permit and
one-shot private attempt. No sockets, SMTP clients, Keychain, production
credentials or true delivery claims. A simulated final 250 is not proof
that an actual SMTP service accepted a message.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3

import multi_sales_mail_hub_boundary_m667 as BOUNDARY
import multi_sales_mail_hub_keys_m665 as KEYS
import multi_sales_mail_hub_reconcile_m668 as RECON


class EvidenceError(ValueError):
    pass


# Precisely allowed fake protocol paths. This is not a free-text SMTP log.
# Each transition is named by the mock, not by a network-originating source.
SCRIPTS={
    "failed_before_connect":("connect_failed",),
    "mail_rejected":("connected","mail_5xx"),
    "rcpt_rejected":("connected","mail_250","rcpt_5xx"),
    "data_rejected":("connected","mail_250","rcpt_250","data_5xx"),
    "lost_after_body":("connected","mail_250","rcpt_250","data_354",
                       "mime_written","connection_lost"),
    "accepted":("connected","mail_250","rcpt_250","data_354",
                "mime_written","final_250"),
    "final_4xx":("connected","mail_250","rcpt_250","data_354",
                 "mime_written","final_4xx"),
    "final_5xx":("connected","mail_250","rcpt_250","data_354",
                 "mime_written","final_5xx"),
}
OUTCOMES={
    "failed_before_connect":"mock_pre_data_failure",
    "mail_rejected":"mock_pre_data_failure",
    "rcpt_rejected":"mock_pre_data_failure",
    "data_rejected":"mock_pre_data_failure",
    "lost_after_body":"mock_submission_unknown",
    "accepted":"mock_server_accepted",
    "final_4xx":"mock_server_rejected",
    "final_5xx":"mock_server_rejected",
}

WORKER_SCHEMA="""CREATE TABLE IF NOT EXISTS m669_phase_evidence(
 slot TEXT NOT NULL,email_id TEXT NOT NULL,
 account_id TEXT NOT NULL,owner_user_id TEXT NOT NULL,
 approved_hash TEXT NOT NULL,mime_sha256 TEXT NOT NULL,
 attempt_revision INTEGER NOT NULL,
 signed_record_json TEXT NOT NULL,
 PRIMARY KEY(slot,email_id)
)"""
REVIEW_SCHEMA="""CREATE TABLE IF NOT EXISTS m669_evidence_reviews(
 slot TEXT NOT NULL,email_id TEXT NOT NULL,
 account_id TEXT NOT NULL,owner_user_id TEXT NOT NULL,
 approved_hash TEXT NOT NULL,mime_sha256 TEXT NOT NULL,
 evidence_hash TEXT,classification TEXT NOT NULL,
 review_revision INTEGER NOT NULL,
 PRIMARY KEY(slot,email_id)
)"""


def _guard(spec,crm_db):
    RECON._guard(spec,crm_db)


def _attempt(queue,spec,email_id):
    attempt=BOUNDARY._attempt_status(queue,spec,email_id)
    if not attempt or attempt["state"]!="delivery_unknown":
        raise EvidenceError("No one-shot reserved attempt")
    return attempt


def _verified_payload(spec,record,attempt,email_id):
    try:
        payload=KEYS.fixture_keyring(spec).verify(
            record,"receipt",new_operation=False)
    except KEYS.KeyIsolationError:
        raise EvidenceError("Untrusted fictional worker evidence") from None
    keys={"email_id","approved_hash","mime_sha256","attempt_revision",
          "script","stages","classification"}
    if (not isinstance(payload,dict) or set(payload)!=keys or
        payload["email_id"]!=email_id or
        payload["approved_hash"]!=attempt["approved_hash"] or
        payload["mime_sha256"]!=attempt["mime_sha256"] or
        type(payload["attempt_revision"]) is not int or
        payload["attempt_revision"]!=attempt["revision"]):
        raise EvidenceError("Worker record not bound to immutable attempt")
    script=payload["script"]
    if (not isinstance(script,str) or script not in SCRIPTS or
        payload["stages"]!=list(SCRIPTS[script]) or
        payload["classification"]!=OUTCOMES[script]):
        raise EvidenceError("SMTP protocol phases are forged or out of order")
    return payload


def _read_worker(queue,spec,email_id):
    attempt=_attempt(queue,spec,email_id)
    try:
        rows=queue.execute("""SELECT account_id,owner_user_id,approved_hash,
             mime_sha256,attempt_revision,signed_record_json
             FROM m669_phase_evidence WHERE slot=? AND email_id=?""",
             (spec.slot,email_id)).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            rows=[]
        else:
            raise
    if len(rows)>1:
        raise EvidenceError("Duplicate worker evidence")
    if not rows:
        return attempt,None,None
    row=rows[0]
    if row[:5]!=(spec.account_id,spec.owner_user_id,
                 attempt["approved_hash"],attempt["mime_sha256"],
                 attempt["revision"]):
        raise EvidenceError("Cross-account or stale worker evidence")
    try:
        record=json.loads(row[5])
    except (TypeError,ValueError):
        raise EvidenceError("Worker evidence JSON corrupted") from None
    payload=_verified_payload(spec,record,attempt,email_id)
    digest=hashlib.sha256(KEYS.canonical(record)).hexdigest()
    return attempt,payload,digest


def simulate_worker_capture(spec,crm_db,email_id,scenario:str)->dict:
    """Bind scripted fake SMTP phases to an existing one-shot attempt.

    This function never sends data. Exactly one distinct record is allowed;
    a duplicate returns the existing assertion and never records a second
    transport event or creates a second attempt.
    """
    _guard(spec,crm_db)
    if scenario not in SCRIPTS or not isinstance(email_id,str):
        raise EvidenceError("Unrecognized scripted scenario")
    # The previously frozen CRM record must be genuine and version-bound.
    try:
        with sqlite3.connect(crm_db.resolve().as_uri()+"?mode=ro",
                             uri=True,timeout=5) as crm:
            crm.execute("PRAGMA query_only=ON")
            permit=RECON._permit_row(crm,spec,email_id)
    except (sqlite3.Error,OSError):
        raise EvidenceError("Frozen CRM permit inaccessible") from None
    if not permit or permit[5] not in ("frozen","submission_unknown"):
        raise EvidenceError("Frozen CRM permit is missing or completed")
    with sqlite3.connect(spec.queue_path,timeout=10,isolation_level=None) as q:
        q.execute("BEGIN IMMEDIATE")
        try:
            q.execute(WORKER_SCHEMA)
            attempt=_attempt(q,spec,email_id)
            if (permit[2]!=attempt["approved_hash"] or
                permit[3]!=attempt["send_at_beijing"] or
                permit[4]!=attempt["mime_sha256"]):
                raise EvidenceError("CRM/worker immutable versions conflict")
            payload={"email_id":email_id,
                     "approved_hash":attempt["approved_hash"],
                     "mime_sha256":attempt["mime_sha256"],
                     "attempt_revision":attempt["revision"],
                     "script":scenario,"stages":list(SCRIPTS[scenario]),
                     "classification":OUTCOMES[scenario]}
            signed=KEYS.fixture_keyring(spec).sign("receipt",payload)
            raw=KEYS.canonical(signed).decode("ascii")
            old=q.execute("""SELECT signed_record_json FROM m669_phase_evidence
                    WHERE slot=? AND email_id=?""",
                    (spec.slot,email_id)).fetchone()
            if old:
                if old[0]!=raw:
                    raise EvidenceError("Conflicting immutable SMTP phase evidence")
                replay=True
            else:
                q.execute("""INSERT INTO m669_phase_evidence VALUES
                         (?,?,?,?,?,?,?,?)""",
                    (spec.slot,email_id,spec.account_id,spec.owner_user_id,
                     attempt["approved_hash"],attempt["mime_sha256"],
                     attempt["revision"],raw))
                replay=False
            q.commit()
        except BaseException:
            q.rollback()
            raise
    return {"account_id":spec.account_id,"email_id":email_id,
            "classification":OUTCOMES[scenario],"replay":replay,
            "mock_only":True,"real_smtp_actions":0,
            "retry_allowed":False,"delivery_confirmed":False,
            "can_send":False}


def inspect_readonly(spec,crm_db,email_id)->dict:
    _guard(spec,crm_db)
    if not isinstance(email_id,str) or not email_id.startswith("EML-FICT-"):
        raise EvidenceError("Only fictional email IDs")
    try:
        with sqlite3.connect(spec.queue_path.resolve().as_uri()+"?mode=ro",
                             uri=True,timeout=5) as q:
            q.execute("PRAGMA query_only=ON")
            attempt,payload,hashval=_read_worker(q,spec,email_id)
    except (sqlite3.Error,OSError):
        raise EvidenceError("Evidence ledger unavailable") from None
    return {"email_id":email_id,"account_id":spec.account_id,
            "slot":spec.slot,"attempt_revision":attempt["revision"],
            "approved_hash":attempt["approved_hash"],
            "send_at_beijing":attempt["send_at_beijing"],
            "mime_sha256":attempt["mime_sha256"],
            "classification":(payload["classification"] if payload
                              else "mock_outcome_unobserved"),
            "stage_count":len(payload["stages"]) if payload else 0,
            "evidence_hash":hashval,
            "is_real_smtp_evidence":False,"actual_smtp_accepted":False,
            "delivery_confirmed":False,"retry_allowed":False,
            "can_send":False}


def reconcile_review(crm_db,spec,email_id)->dict:
    """Conservative CRM-side review; leaves formal email_outbox untouched."""
    result=inspect_readonly(spec,crm_db,email_id)
    with sqlite3.connect(crm_db,timeout=10,isolation_level=None) as crm:
        crm.execute("BEGIN IMMEDIATE")
        try:
            crm.execute(REVIEW_SCHEMA)
            permit=RECON._permit_row(crm,spec,email_id)
            if (not permit or permit[5] in ("cancelled","evidence_conflict")
                or permit[2]!=result["approved_hash"]
                or permit[3]!=result["send_at_beijing"]
                or permit[4]!=result["mime_sha256"]
                or permit[6] not in (None,result["attempt_revision"])):
                raise EvidenceError("CRM frozen permit not reconcilable")
            status=crm.execute("""SELECT e.approval_status,h.state FROM
                email_outbox e JOIN personal_email_handoff_intents h
                ON h.email_id=e.id WHERE e.id=?""",(email_id,)).fetchone()
            if not status:
                raise EvidenceError("Formal mail no longer exists")
            classification=result["classification"]
            if status[0]!="approved" or status[1] not in ("in_flight","accepted"):
                classification="post_attempt_revocation_review"
            old=crm.execute("""SELECT approved_hash,mime_sha256,evidence_hash,
                  classification,review_revision FROM m669_evidence_reviews
                  WHERE slot=? AND email_id=?""",(spec.slot,email_id)).fetchone()
            if old:
                if (old[:2]!=(permit[2],permit[4])
                    or old[2] and result["evidence_hash"] and
                       old[2]!=result["evidence_hash"]
                    or old[3]=="evidence_conflict"):
                    raise EvidenceError("Previous CRM evidence review conflicts")
                if old[2] and not result["evidence_hash"]:
                    raise EvidenceError("Committed evidence cannot disappear")
                # A transition from unobserved to a later single immutable
                # worker event is allowed; do not infer actual delivery.
                revision=old[4]+int((old[2] or "")!=
                                    (result["evidence_hash"] or "") or
                                    old[3]!=classification)
                crm.execute("""UPDATE m669_evidence_reviews
                       SET evidence_hash=?,classification=?,review_revision=?
                       WHERE slot=? AND email_id=?""",
                       (result["evidence_hash"],classification,revision,
                        spec.slot,email_id))
            else:
                revision=1
                crm.execute("""INSERT INTO m669_evidence_reviews VALUES
                    (?,?,?,?,?,?,?, ?,?)""",
                    (spec.slot,email_id,spec.account_id,spec.owner_user_id,
                     permit[2],permit[4],result["evidence_hash"],
                     classification,revision))
            crm.commit()
        except BaseException:
            crm.rollback()
            raise
    return {**result,"classification":classification,
            "review_revision":revision,"crm_marked_sent":False,
            "manual_reconciliation_required":True,
            "release_authorized":False}


def forbid_real_transport(*_args,**_kwargs):
    raise EvidenceError("Actual SMTP evidence capture is not commissioned")
