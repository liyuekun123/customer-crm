"""M6-68: TWO-LEDGER permit and SMTP-fact reconciliation rehearsal.

This module operates solely on example.test and two disposable SQLite DBs.
There is NO SMTP, no Keychain, no network, no production route and no way
to mark real mail sent. A mock 250 is not actual SMTP acceptance or delivery.

The CRM/worker databases are *not* atomically commit-capable. A frozen
permit can be revoked concurrently, so this is not a production send grant.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path

import multi_sales_mail_hub_boundary_m667 as BOUNDARY
import multi_sales_mail_hub_handoff_m663 as HANDOFF
import multi_sales_mail_hub_keys_m665 as KEYS
import multi_sales_mail_hub_presend_m665 as PRESEND


class ReconciliationError(ValueError):
    pass


CRM_SCHEMA="""CREATE TABLE IF NOT EXISTS m668_frozen_permits(
 slot TEXT NOT NULL,email_id TEXT NOT NULL,
 account_id TEXT NOT NULL,owner_user_id TEXT NOT NULL,
 approved_hash TEXT NOT NULL,send_at_beijing TEXT NOT NULL,
 mime_sha256 TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN
 ('frozen','submission_unknown','mock_acceptance_observed',
  'evidence_conflict','cancelled')),
 worker_revision INTEGER, mock_event_hash TEXT,
 PRIMARY KEY(slot,email_id)
)"""

WORKER_SCHEMA="""CREATE TABLE IF NOT EXISTS m668_smtp_mock_events(
 slot TEXT NOT NULL,email_id TEXT NOT NULL,
 account_id TEXT NOT NULL,owner_user_id TEXT NOT NULL,
 approved_hash TEXT NOT NULL,mime_sha256 TEXT NOT NULL,
 attempt_revision INTEGER NOT NULL,
 mock_result TEXT NOT NULL CHECK(mock_result IN
   ('smtp_250','timeout','connection_failed')),
 event_hash TEXT NOT NULL,
 PRIMARY KEY(slot,email_id)
)"""
FACTS=frozenset(("smtp_250","timeout","connection_failed"))


def _guard(spec,crm_database):
    BOUNDARY._synthetic_only(spec,crm_database)
    if not spec.sender.endswith("@example.test"):
        raise ReconciliationError("Real mail reconciliation forbidden")


def _permit_row(conn,spec,email_id):
    row=conn.execute("""SELECT account_id,owner_user_id,approved_hash,
          send_at_beijing,mime_sha256,state,worker_revision,mock_event_hash
          FROM m668_frozen_permits WHERE slot=? AND email_id=?""",
          (spec.slot,email_id)).fetchone()
    if row and row[:2]!=(spec.account_id,spec.owner_user_id):
        raise ReconciliationError("CRM frozen permit crosses owner")
    return row


def freeze(crm_database:Path,spec,assertion:dict,encoded_mime:str,
           envelope_from:str,envelope_to:list[str])->dict:
    """Freeze immutable content hash and exact MIME into synthetic CRM.

    A frozen permit is a *non-sending* ledger record, not SMTP authority.
    Must have current formal human approval and independent queued job.
    """
    _guard(spec,crm_database)
    msg,raw=BOUNDARY.parse_fictional_mime(encoded_mime)
    claim=BOUNDARY.verify_signed_mime(spec,assertion,raw)
    eid=claim["email_id"]
    digest=claim["approved_hash"]
    if not isinstance(eid,str) or not eid.startswith("EML-FICT-"):
        raise ReconciliationError("Unknown fictional frozen mail ID")
    try:
        proof=PRESEND.check_physical_message(
            crm_database,spec.queue_path,spec,eid,digest,
            msg,envelope_from,envelope_to)
    except PRESEND.PhysicalProofError as exc:
        raise ReconciliationError("Human or physical MIME proof invalid") from exc
    if not proof["physical_mime_equal"] or proof["can_send"]:
        raise ReconciliationError("Physical proof is not a send grant")
    checksum=hashlib.sha256(raw).hexdigest()
    try:
        with sqlite3.connect(crm_database,timeout=10,isolation_level=None) as crm:
            crm.row_factory=sqlite3.Row
            crm.execute("BEGIN IMMEDIATE")
            try:
                crm.execute(CRM_SCHEMA)
                # Read current formal CRM approval while holding CRM write
                # lock, so a concurrent revocation cannot commit during
                # THIS snapshot. It still cannot freeze the worker DB.
                HANDOFF.verify_handoff(
                    crm,spec,eid,digest,claim["send_at_beijing"])
                old=_permit_row(crm,spec,eid)
                if old:
                    if old[:5]!=(spec.account_id,spec.owner_user_id,
                                 digest,claim["send_at_beijing"],checksum):
                        raise ReconciliationError("Frozen immutable permit conflict")
                    raise ReconciliationError("Existing permit cannot be re-frozen")
                crm.execute("""INSERT INTO m668_frozen_permits
                   (slot,email_id,account_id,owner_user_id,approved_hash,
                    send_at_beijing,mime_sha256,state)
                   VALUES(?,?,?,?,?,?,?,'frozen')""",
                   (spec.slot,eid,spec.account_id,spec.owner_user_id,
                    digest,claim["send_at_beijing"],checksum))
                crm.commit()
            except BaseException:
                crm.rollback()
                raise
    except (sqlite3.Error,OSError,HANDOFF.HandoffProofError) as exc:
        raise ReconciliationError("Cannot freeze current approved email") from exc
    return {"email_id":eid,"account_id":spec.account_id,"slot":spec.slot,
            "state":"frozen","can_send":False,
            "smtp_called":False,"delivery_confirmed":False,
            "retry_allowed":False}


def checked_boundary(crm_database:Path,spec,assertion,encoded_mime,
                     envelope_from,envelope_to,*,after_commit=None)->dict:
    """Additional frozen-CRM permit check before M6-67's one-shot CAS.

    The M6-67 boundary again verifies current human approval. Cross-DB
    revocation races remain a production blocker, hence only fake accounts.
    """
    _guard(spec,crm_database)
    _msg,raw=BOUNDARY.parse_fictional_mime(encoded_mime)
    claim=BOUNDARY.verify_signed_mime(spec,assertion,raw)
    eid=claim["email_id"]
    try:
        with sqlite3.connect(Path(crm_database).resolve().as_uri()+"?mode=ro",
                             uri=True,timeout=5) as crm:
            crm.execute("PRAGMA query_only=ON")
            row=_permit_row(crm,spec,eid)
            if (not row or row[5]!="frozen"
                or row[2]!=claim["approved_hash"]
                or row[3]!=claim["send_at_beijing"]
                or row[4]!=hashlib.sha256(raw).hexdigest()):
                raise ReconciliationError("Frozen permit absent or invalid")
    except (sqlite3.Error,OSError) as exc:
        raise ReconciliationError("Cannot inspect frozen permit") from exc
    return BOUNDARY.simulate_boundary(
        spec,crm_database,assertion,encoded_mime,
        envelope_from,envelope_to,after_commit=after_commit)


def mock_smtp_event(spec,crm_database:Path,email_id:str,assertion:dict)->dict:
    """Worker-owned mock SMTP fact, independently signed by fake key.

    Only one immutable fact can be stored. A conflicting later result is
    NOT overwritten and never grants retry or delivery certification.
    """
    _guard(spec,crm_database)
    try:fact=KEYS.fixture_keyring(spec).verify(
        assertion,"receipt",new_operation=True)
    except KEYS.KeyIsolationError:
        raise ReconciliationError("Mock fact not signed by same worker") from None
    if (not isinstance(fact,dict)
        or set(fact)!={"email_id","approved_hash","mime_sha256",
                       "attempt_revision","mock_result"}
        or fact["email_id"]!=email_id or fact["mock_result"] not in FACTS
        or type(fact["attempt_revision"]) is not int):
        raise ReconciliationError("Mock SMTP fact fields invalid")
    event_hash=hashlib.sha256(
        KEYS.canonical(fact)).hexdigest()
    with sqlite3.connect(spec.queue_path,timeout=10,isolation_level=None) as q:
        q.execute("BEGIN IMMEDIATE")
        try:
            q.execute(WORKER_SCHEMA)
            attempt=BOUNDARY._attempt_status(q,spec,email_id)
            if (not attempt or attempt["state"]!="delivery_unknown"
                or attempt["approved_hash"]!=fact["approved_hash"]
                or attempt["mime_sha256"]!=fact["mime_sha256"]
                or attempt["revision"]!=fact["attempt_revision"]):
                raise ReconciliationError("Worker attempt differs from mock fact")
            existing=q.execute("""SELECT event_hash FROM m668_smtp_mock_events
                 WHERE slot=? AND email_id=?""",(spec.slot,email_id)).fetchone()
            if existing:
                if existing[0]!=event_hash:
                    raise ReconciliationError("Conflicting immutable worker fact")
                replay=True
            else:
                q.execute("""INSERT INTO m668_smtp_mock_events
                  VALUES(?,?,?,?,?,?,?, ?,?)""",
                  (spec.slot,email_id,spec.account_id,spec.owner_user_id,
                   fact["approved_hash"],fact["mime_sha256"],
                   fact["attempt_revision"],fact["mock_result"],event_hash))
                replay=False
            q.commit()
        except BaseException:
            q.rollback()
            raise
    return {"account_id":spec.account_id,"email_id":email_id,
            "state":"mock_fact_recorded","replay":replay,
            "actual_smtp_accepted":False,"delivery_confirmed":False,
            "retry_allowed":False,"can_send":False}


def reconcile(crm_database:Path,spec,email_id:str)->dict:
    """Reconstruct CRM view from immutable worker evidence after crash.

    No automatic SMTP retries or real sent state. If worker absent, mark
    pending unknown; caller must reconcile / confirm worker stopped.
    """
    _guard(spec,crm_database)
    if not isinstance(email_id,str) or not email_id.startswith("EML-FICT-"):
        raise ReconciliationError("Fictional email ID required")
    # Inspect worker first. Refuse to turn an absent receipt into success.
    try:
        with sqlite3.connect(spec.queue_path.resolve().as_uri()+"?mode=ro",
                             uri=True,timeout=5) as worker:
            worker.execute("PRAGMA query_only=ON")
            attempt=BOUNDARY._attempt_status(worker,spec,email_id)
            try:
                facts=worker.execute("""SELECT account_id,owner_user_id,
                 approved_hash,mime_sha256,attempt_revision,mock_result,
                 event_hash FROM m668_smtp_mock_events
                 WHERE slot=? AND email_id=?""",(spec.slot,email_id)).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc):
                    facts=[]
                else:
                    raise
    except (sqlite3.Error,OSError,BOUNDARY.BoundaryIsolationError) as exc:
        raise ReconciliationError("Worker evidence unavailable") from exc
    if len(facts)>1:
        raise ReconciliationError("Worker fact not unique")
    fact=facts[0] if facts else None
    if fact and (not attempt
        or fact[:5]!=(spec.account_id,spec.owner_user_id,
                     attempt["approved_hash"],attempt["mime_sha256"],
                     attempt["revision"])
        or fact[5] not in FACTS):
        raise ReconciliationError("Cross-owner or divergent worker fact")
    if fact:
        payload={"email_id":email_id,"approved_hash":fact[2],
                 "mime_sha256":fact[3],"attempt_revision":fact[4],
                 "mock_result":fact[5]}
        if hashlib.sha256(KEYS.canonical(payload)).hexdigest()!=fact[6]:
            raise ReconciliationError("Worker mock SMTP fact integrity invalid")
    next_state=("mock_acceptance_observed" if fact and fact[5]=="smtp_250"
                else "submission_unknown")
    try:
        with sqlite3.connect(crm_database,timeout=10,isolation_level=None) as crm:
            crm.execute("BEGIN IMMEDIATE")
            try:
                crm.execute(CRM_SCHEMA)
                permit=_permit_row(crm,spec,email_id)
                if not permit:
                    raise ReconciliationError("CRM frozen permit missing")
                if (attempt and
                    (permit[2]!=attempt["approved_hash"]
                     or permit[3]!=attempt["send_at_beijing"]
                     or permit[4]!=attempt["mime_sha256"])):
                    raise ReconciliationError("Worker and CRM immutable versions conflict")
                if permit[5]=="cancelled":
                    if attempt:
                        raise ReconciliationError("Cancelled permit has worker attempt")
                    raise ReconciliationError("Cancelled permit cannot reconcile")
                if permit[5]=="evidence_conflict":
                    raise ReconciliationError("Conflict must remain quarantined")
                # A second, conflicting evidence event must quarantine rather
                # than overwrite any previous recorded worker fact.
                prior_hash=permit[7]
                if prior_hash and fact and prior_hash!=fact[6]:
                    next_state="evidence_conflict"
                if permit[5]=="mock_acceptance_observed" and next_state!="mock_acceptance_observed":
                    next_state="evidence_conflict"
                if not attempt and permit[5]!="frozen":
                    next_state="evidence_conflict"
                revision=attempt["revision"] if attempt else None
                crm.execute("""UPDATE m668_frozen_permits
                  SET state=?,worker_revision=?,mock_event_hash=?
                  WHERE slot=? AND email_id=?""",
                  (next_state,revision,fact[6] if fact else prior_hash,
                   spec.slot,email_id))
                crm.commit()
            except BaseException:
                crm.rollback()
                raise
    except (sqlite3.Error,OSError) as exc:
        raise ReconciliationError("CRM reconciliation persistence failed") from exc
    return {"account_id":spec.account_id,"email_id":email_id,
            "slot":spec.slot,"state":next_state,
            "worker_attempt_recorded":bool(attempt),
            "mock_smtp_250_observed":bool(fact and fact[5]=="smtp_250"),
            "retry_allowed":False,"delivery_confirmed":False,
            "crm_marked_sent":False,"real_smtp_actions":0,
            "next_action":"manual_reconcile_no_retry","can_send":False}


def forbid_production_dispatch(*_args,**_kw):
    raise ReconciliationError("M6-68 production SMTP dispatch not commissioned")
