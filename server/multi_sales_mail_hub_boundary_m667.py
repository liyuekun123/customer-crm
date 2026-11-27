"""M6-67 simulated *last* SMTP boundary with a durable one-shot attempt.

Only example.test + isolated CRM_TEST_MODE test DBs. No SMTP/IMAP, networking,
real Keychain, production route, or delivery capability. Once the final MIME
preflight succeeds, a one-way transition is COMMITTED before a hypothetical
SMTP operation. If the process dies, status is UNKNOWN, never retried.
"""
from __future__ import annotations

import base64
import hashlib
import os
import sqlite3
import tempfile
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path

import multi_sales_mail_hub_handoff_m663 as HANDOFF
import multi_sales_mail_hub_keys_m665 as KEYS
import multi_sales_mail_hub_presend_m665 as PRESEND
import multi_sales_mail_hub_runtime_m659 as RUNTIME


class BoundaryIsolationError(ValueError):
    pass


SCHEMA="""CREATE TABLE IF NOT EXISTS m667_submission_attempts(
 slot TEXT NOT NULL,email_id TEXT NOT NULL,
 account_id TEXT NOT NULL,owner_user_id TEXT NOT NULL,
 approved_hash TEXT NOT NULL,send_at_beijing TEXT NOT NULL,
 mime_sha256 TEXT NOT NULL,attempt_revision INTEGER NOT NULL,
 state TEXT NOT NULL CHECK(state='delivery_unknown'),
 PRIMARY KEY(slot,email_id)
)"""
MAX_MIME=262144


def _synthetic_only(spec,crm_path):
    temp=Path(tempfile.gettempdir()).resolve()
    if (os.environ.get("CRM_TEST_MODE")!="1"
        or not isinstance(spec,RUNTIME.RuntimeSpec)
        or not spec.sender.endswith("@example.test")
        or spec.slot!=RUNTIME.HUB._slot(spec.account_id,spec.sender)
        or RUNTIME._read_control(spec)!="provisioned_inactive"
        or RUNTIME._unsafe_path(spec.queue_path)
        or temp not in spec.queue_path.resolve().parents
        or temp not in Path(crm_path).resolve().parents):
        raise BoundaryIsolationError("Real SMTP boundary is disabled")


def parse_fictional_mime(encoded:str)->tuple[EmailMessage,bytes]:
    if not isinstance(encoded,str) or not encoded or len(encoded)>MAX_MIME*2:
        raise BoundaryIsolationError("Missing or oversized fictional MIME")
    try:
        raw=base64.b64decode(encoded,validate=True)
        if not raw or len(raw)>MAX_MIME:
            raise BoundaryIsolationError("Fictional MIME exceeds size limit")
        msg=BytesParser(policy=policy.default).parsebytes(raw)
    except (ValueError,TypeError,UnicodeError) as exc:
        raise BoundaryIsolationError("Invalid encoded MIME") from exc
    if not isinstance(msg,EmailMessage) or msg.defects:
        raise BoundaryIsolationError("Malformed fictional MIME")
    return msg,raw


def verify_signed_mime(spec,assertion,raw:bytes,*,keyring=None)->dict:
    """No caller can replace signed MIME or switch account between checks."""
    if not isinstance(raw,bytes) or not raw or len(raw)>MAX_MIME:
        raise BoundaryIsolationError("MIME outside fictional size bounds")
    ring=keyring if keyring is not None else KEYS.fixture_keyring(spec)
    try: claim=ring.verify(assertion,"mime_proof",new_operation=True)
    except KEYS.KeyIsolationError:
        raise BoundaryIsolationError("Current account MIME proof invalid") from None
    if (not isinstance(claim,dict)
        or set(claim)!={"email_id","approved_hash","send_at_beijing","mime_sha256"}
        or claim["mime_sha256"]!=hashlib.sha256(raw).hexdigest()):
        raise BoundaryIsolationError("Signed MIME bytes or snapshot changed")
    return claim


def _attempt_status(queue,spec,email_id):
    entries=queue.execute("""SELECT account_id,owner_user_id,approved_hash,
      send_at_beijing,mime_sha256,attempt_revision,state
      FROM m667_submission_attempts WHERE slot=? AND email_id=?""",
      (spec.slot,email_id)).fetchall()
    if len(entries)>1:
        raise BoundaryIsolationError("Duplicate durable attempt")
    if not entries:
        return None
    a=entries[0]
    if a[0]!=spec.account_id or a[1]!=spec.owner_user_id or a[6]!="delivery_unknown":
        raise BoundaryIsolationError("Attempt crosses immutable mailbox")
    return {"email_id":email_id,"account_id":spec.account_id,
            "slot":spec.slot,"approved_hash":a[2],"send_at_beijing":a[3],
            "mime_sha256":a[4],"revision":a[5],
            "state":"delivery_unknown","retry_allowed":False,
            "delivery_confirmed":False,"smtp_called":False,"can_send":False}


def status_readonly(spec,email_id)->dict:
    """Read evidence even when a crash made the original receipt disappear."""
    if not isinstance(email_id,str) or not email_id.startswith("EML-FICT-"):
        raise BoundaryIsolationError("Fictional email ID required")
    if not spec.sender.endswith("@example.test"):
        raise BoundaryIsolationError("Only fictional mailbox status")
    if RUNTIME._unsafe_path(spec.queue_path):
        raise BoundaryIsolationError("Queue path not trusted")
    try:
        with sqlite3.connect(spec.queue_path.resolve().as_uri()+"?mode=ro",
                             uri=True,timeout=5) as queue:
            queue.execute("PRAGMA query_only=ON")
            return _attempt_status(queue,spec,email_id) or {
                "email_id":email_id,"account_id":spec.account_id,
                "slot":spec.slot,"state":"no_attempt_recorded",
                "retry_allowed":False,"delivery_confirmed":False,
                "smtp_called":False,"can_send":False}
    except (sqlite3.Error,OSError):
        raise BoundaryIsolationError("Private attempt status unavailable") from None


def simulate_boundary(spec,crm_path,assertion,encoded_mime,
                      envelope_from,envelope_to,*,after_commit=None,
                      dispatch_ref=None)->dict:
    """Durable one-shot reservation, NO SMTP send and no fake delivery claim.

    A physical SMTP implementation is NOT wired here. The transition to
    delivery_unknown is conservative even if zero network bytes were sent.
    """
    _synthetic_only(spec,crm_path)
    if not isinstance(envelope_to,list) or len(envelope_to)>15:
        raise BoundaryIsolationError("Invalid fictional envelope")
    message,raw=parse_fictional_mime(encoded_mime)
    claim=verify_signed_mime(spec,assertion,raw)
    eid=claim["email_id"]
    digest=claim["approved_hash"]
    if not isinstance(eid,str) or not eid.startswith("EML-FICT-"):
        raise BoundaryIsolationError("Fictional ID required")
    if not isinstance(digest,str) or len(digest)!=64:
        raise BoundaryIsolationError("Approval digest required")
    # Genuine cross-table, attachment-byte, header and recipient preflight.
    try:
        proof=PRESEND.check_physical_message(
            crm_path,spec.queue_path,spec,eid,digest,
            message,envelope_from,envelope_to,dispatch_ref=dispatch_ref)
    except PRESEND.PhysicalProofError as exc:
        raise BoundaryIsolationError("Last physical preflight rejected") from exc
    if not proof["physical_mime_equal"] or proof["can_send"]:
        raise BoundaryIsolationError("Physical proof cannot be a send grant")
    try:
        with sqlite3.connect(spec.queue_path,timeout=10,
                             isolation_level=None) as queue:
            queue.execute("BEGIN IMMEDIATE")
            try:
                queue.execute(SCHEMA)
                if _attempt_status(queue,spec,eid):
                    raise BoundaryIsolationError("Submission attempt already reserved")
                old=queue.execute("""SELECT account_id,owner_user_id,
                  sender,approved_hash,send_at_beijing,state,revision
                  FROM m664_offline_handoffs WHERE slot=? AND email_id=?""",
                  (spec.slot,eid)).fetchone()
                if (not old or old!=(spec.account_id,spec.owner_user_id,
                      spec.sender,digest,claim["send_at_beijing"],"queued",
                      proof["durable_revision"])):
                    raise BoundaryIsolationError("Queue changed before reservation")
                # Revalidate the current human approval while holding queue
                # lock. Cross-database atomic approval cannot be guaranteed
                # here, so future real SMTP remains hard-disabled.
                HANDOFF.verify_readonly(
                    crm_path,spec,eid,digest,claim["send_at_beijing"],
                    dispatch_ref=dispatch_ref)
                updated=queue.execute("""UPDATE m664_offline_handoffs
                   SET state='delivery_unknown',revision=revision+1
                   WHERE slot=? AND email_id=? AND state='queued'
                     AND revision=?""",
                   (spec.slot,eid,proof["durable_revision"])).rowcount
                if updated!=1:
                    raise BoundaryIsolationError("Queue CAS reservation rejected")
                revision=proof["durable_revision"]+1
                queue.execute("""INSERT INTO m667_submission_attempts VALUES
                     (?,?,?,?,?,?,? ,?,'delivery_unknown')""",
                     (spec.slot,eid,spec.account_id,spec.owner_user_id,
                      digest,claim["send_at_beijing"],
                      hashlib.sha256(raw).hexdigest(),revision))
                queue.commit()
            except BaseException:
                queue.rollback()
                raise
        # Failure injection here is exactly a crash after durable commit.
        # Neither normal nor injected code has a physical send primitive.
        if after_commit is not None:
            after_commit()
        return {"ok":True,"account_id":spec.account_id,
                "slot":spec.slot,"email_id":eid,"revision":revision,
                "state":"delivery_unknown","retry_allowed":False,
                "delivery_confirmed":False,"smtp_called":False,
                "smtp_messages_sent":0,"can_send":False}
    except (OSError,sqlite3.Error,HANDOFF.HandoffProofError) as exc:
        raise BoundaryIsolationError("Durable boundary operation failed") from exc


def forbid_real_send(*_a,**_kw):
    raise BoundaryIsolationError("Production SMTP last-mile gate not released")
