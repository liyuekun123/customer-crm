"""M742 two-employee fictional SMTP-worker rehearsal, NEVER live dispatch.

Reuses M729's fresh immutable approval/MIME/attachment/thread/local-hours
preflight and M667's conservative per-account one-shot CAS. M740 owner +
credential-revision AUTH evidence is required for *rehearsal*, never a
production send grant. A NEW global synthetic ledger commits a one-shot
delivery_unknown claim BEFORE account-specific reservation. A crash,
cancel, duplicate legacy ID, or uncertain SMTP outcome is NEVER retried.

This is deliberately NOT cross-database atomic production delivery.
The real 4192 scheduler has no writer-exclusion lock; no production SMTP
client exists in this module. All writes are to disposable example.test
SQLite files under the OS temp directory with CRM_TEST_MODE=1.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import multi_sales_mail_hub_boundary_m667 as BOUNDARY
import multi_sales_mail_hub_dispatch_gate_m729 as GATE
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_smtp_settings_m736 as SETTINGS
import multi_sales_smtp_auth_receipt_m740 as RECEIPT

SCHEMA="""CREATE TABLE IF NOT EXISTS m742_global_claims(
 email_id TEXT PRIMARY KEY,
 account_id TEXT NOT NULL, owner_user_id TEXT NOT NULL,
 slot TEXT NOT NULL, profile_revision TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state='delivery_unknown')
)"""


class ShadowWorkerRefused(ValueError):
    pass


def _temp_file(path:Path)->Path:
    path=Path(path).absolute()
    temp=Path(tempfile.gettempdir()).resolve()
    if (temp not in path.resolve().parents or path.is_symlink()
            or path.parent.is_symlink()):
        raise ShadowWorkerRefused("Synthetic storage not isolated")
    return path


@dataclass(frozen=True)
class ShadowJob:
    account_id:str
    owner_user_id:str
    profile_revision:str
    assertion:dict
    encoded_mime:str
    envelope_from:str
    envelope_to:tuple[str,...]


class DualShadowWorker:
    def __init__(self,crm_db:Path,runtime_root:Path,specs:tuple,
                 old_queues:tuple[Path,...]):
        if os.environ.get("CRM_TEST_MODE")!="1" or len(specs)!=2:
            raise ShadowWorkerRefused("Exactly two fictional accounts required")
        self.db=_temp_file(crm_db)
        self.root=_temp_file(runtime_root)
        self.specs=tuple(specs)
        if (len(old_queues)!=2 or
            len({str(x) for x in old_queues})!=2):
            raise ShadowWorkerRefused("Two independent legacy queues required")
        self.legacy=tuple(_temp_file(x) for x in old_queues)
        ids=set()
        owners=set()
        senders=set()
        slots=set()
        queues=set()
        for spec in self.specs:
            BOUNDARY._synthetic_only(spec,self.db)
            expected=RUNTIME.spec_for(
                HUB.inspect_readonly(self.db,spec.owner_user_id,spec.account_id),
                self.root)
            if spec!=expected:
                raise ShadowWorkerRefused("Formal owner or isolated worker changed")
            ids.add(spec.account_id)
            owners.add(spec.owner_user_id)
            senders.add(spec.sender)
            slots.add(spec.slot)
            queues.add(spec.queue_path.resolve())
        if any(len(values)!=2 for values in (ids,owners,senders,slots,queues)):
            raise ShadowWorkerRefused("Cross-employee worker identity collision")
        if any(path.resolve() in queues for path in self.legacy):
            raise ShadowWorkerRefused("Future queue aliases legacy physical queue")
        self.global_ledger=_temp_file(self.db.parent/"m742_fake_global_submission_claims.sqlite")
        if self.global_ledger in queues or self.global_ledger in self.legacy:
            raise ShadowWorkerRefused("Shared ledger path aliases a queue")

    def _spec(self,job:ShadowJob):
        if not isinstance(job,ShadowJob):
            raise ShadowWorkerRefused("Immutable job descriptor required")
        matches=[s for s in self.specs if s.account_id==job.account_id
                 and s.owner_user_id==job.owner_user_id
                 and s.sender==job.envelope_from]
        if len(matches)!=1:
            raise ShadowWorkerRefused("Cross-account sender or owner conflict")
        spec=matches[0]
        now=RUNTIME.spec_for(
            HUB.inspect_readonly(self.db,spec.owner_user_id,spec.account_id),
            self.root)
        if now!=spec:
            raise ShadowWorkerRefused("Sender ownership changed")
        return spec

    def _auth(self,spec,job):
        # No Keychain, password, decryption, or SMTP connection in this worker.
        report=RECEIPT.status(
            self.db,self.root,spec.owner_user_id,spec.account_id)
        profile=SETTINGS._load(self.root,spec)
        current=SETTINGS._revision(profile)
        if (not profile or
            report.get("smtp_auth_proof_current") is not True or
            report.get("can_send") is not False or
            not isinstance(job.profile_revision,str) or
            job.profile_revision!=current):
            raise ShadowWorkerRefused("Current owner-bound SMTP AUTH revision absent")
        return current

    def _check_legacy_and_global(self,email_id):
        # The check alone is not exclusion of the real active 4192 writer.
        # It is exercised only with *fictional* disposable queue databases.
        for path in self.legacy:
            if path.is_symlink() or not path.is_file():
                raise ShadowWorkerRefused("Legacy shadow queue unreadable")
            try:
                with closing(sqlite3.connect(
                    path.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
                    db.execute("PRAGMA query_only=ON")
                    if db.execute(
                        "SELECT COUNT(*) FROM outbox WHERE external_id=?",
                        (email_id,)).fetchone()[0]:
                        raise ShadowWorkerRefused("Legacy queue already owns this message")
            except sqlite3.Error:
                raise ShadowWorkerRefused("Legacy queue proof unavailable") from None
        if self.global_ledger.exists():
            try:
                with closing(sqlite3.connect(self.global_ledger.resolve().as_uri()+
                        "?mode=ro",uri=True,timeout=5)) as db:
                    db.execute("PRAGMA query_only=ON")
                    if db.execute(
                        "SELECT COUNT(*) FROM m742_global_claims WHERE email_id=?",
                        (email_id,)).fetchone()[0]:
                        raise ShadowWorkerRefused("Global delivery already uncertain")
            except sqlite3.Error:
                raise ShadowWorkerRefused("Global attempt evidence unreadable") from None

    def preflight(self,job:ShadowJob,*,now_beijing:datetime)->dict:
        spec=self._spec(job)
        self._auth(spec,job)
        try:
            info=BOUNDARY.verify_signed_mime(
                spec,job.assertion,
                BOUNDARY.parse_fictional_mime(job.encoded_mime)[1])
            evidence=GATE.inspect_fictional_presend(
                self.db,spec,job.assertion,job.encoded_mime,
                job.envelope_from,list(job.envelope_to),
                now_beijing=now_beijing)
        except (BOUNDARY.BoundaryIsolationError,GATE.DispatchGateError):
            raise ShadowWorkerRefused("Frozen SMTP preflight failed") from None
        if (evidence.get("can_send") is not False or
            evidence.get("recipient_and_mime_exact") is not True or
            evidence.get("attachment_binary_receipts_verified") is not True or
            evidence.get("customer_do_not_contact_and_thread_checked") is not True or
            evidence.get("recipient_schedule_is_due") is not True):
            raise ShadowWorkerRefused("Incomplete frozen approval or MIME evidence")
        self._check_legacy_and_global(info["email_id"])
        return {"ok":True,"account_id":spec.account_id,
                "credential_revision_current":True,
                "frozen_approval_and_mime_verified":True,
                "attachment_and_thread_verified":True,
                "recipient_local_hours_verified":True,
                "old_physical_mail_present":False,
                "legacy_4192_writer_exclusion_acquired":False,
                "cross_database_send_atomic":False,
                "real_smtp_attempted":False,
                "smtp_messages_sent":0,"can_send":False}

    def _global_reserve(self,email_id,spec,revision):
        ledger=self.global_ledger
        if ledger.is_symlink():
            raise ShadowWorkerRefused("Global attempt ledger symlink refused")
        try:
            with closing(sqlite3.connect(ledger,timeout=8,isolation_level=None)) as db:
                db.execute("PRAGMA synchronous=FULL")
                db.execute("BEGIN IMMEDIATE")
                try:
                    db.execute(SCHEMA)
                    # Conservative terminal claim: never roll this back after
                    # any subsequent failure or process death.
                    db.execute(
                        """INSERT INTO m742_global_claims
                           VALUES (?,?,?,?,?,'delivery_unknown')""",
                        (email_id,spec.account_id,spec.owner_user_id,
                         spec.slot,revision))
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
        except sqlite3.IntegrityError:
            raise ShadowWorkerRefused("Global message ID already claimed") from None
        except sqlite3.Error:
            raise ShadowWorkerRefused("Global claim persistence unavailable") from None

    def simulate_one_shot(self,job:ShadowJob,*,now_beijing:datetime,
                          after_global_commit=None,
                          after_private_commit=None)->dict:
        if (after_global_commit is not None and not callable(after_global_commit)
            or after_private_commit is not None and
               not callable(after_private_commit)):
            raise ShadowWorkerRefused("Invalid fictional failure hook")
        spec=self._spec(job)
        self.preflight(job,now_beijing=now_beijing)
        claim=BOUNDARY.verify_signed_mime(
            spec,job.assertion,
            BOUNDARY.parse_fictional_mime(job.encoded_mime)[1])
        self._auth(spec,job)
        self._check_legacy_and_global(claim["email_id"])
        # Global claim is committed FIRST, then account queue's CAS.
        # A two-database crash can strand the claim; safe no-retry
        # remains mandatory. This is NOT live atomic SMTP delivery.
        self._global_reserve(claim["email_id"],spec,job.profile_revision)
        if after_global_commit is not None:
            after_global_commit()
        try:
            reserved=GATE.reserve_fictional_one_shot(
                self.db,spec,job.assertion,job.encoded_mime,
                job.envelope_from,list(job.envelope_to),
                now_beijing=now_beijing,after_commit=after_private_commit)
        except (GATE.DispatchGateError,BOUNDARY.BoundaryIsolationError):
            raise ShadowWorkerRefused(
                "Global claim already committed; no automatic retry") from None
        if (reserved.get("state")!="delivery_unknown" or
            reserved.get("can_send") is not False or
            reserved.get("retry_allowed") is not False):
            raise ShadowWorkerRefused("Synthetic reservation violated no-retry")
        return {"ok":True,"account_id":spec.account_id,
                "simulated_state":"delivery_unknown",
                "global_unique_claim_committed":True,
                "private_queue_cas_committed":True,
                "cross_database_send_atomic":False,
                "legacy_4192_writer_exclusion_acquired":False,
                "retry_allowed":False,
                "real_smtp_attempted":False,"smtp_messages_sent":0,
                "can_send":False}

    def global_status(self,email_id:str)->dict:
        if not isinstance(email_id,str) or not email_id.startswith("EML-FICT-"):
            raise ShadowWorkerRefused("Fictional ID required")
        if not self.global_ledger.exists():
            return {"state":"no_claim","retry_allowed":False,"can_send":False}
        with closing(sqlite3.connect(
                self.global_ledger.resolve().as_uri()+"?mode=ro",
                uri=True,timeout=5)) as db:
            db.execute("PRAGMA query_only=ON")
            rows=db.execute(
                "SELECT state FROM m742_global_claims WHERE email_id=? LIMIT 2",
                (email_id,)).fetchall()
        return {"state":rows[0][0] if len(rows)==1 else "no_claim",
                "retry_allowed":False,"can_send":False}

    @staticmethod
    def reject_production_dispatch(*_args,**_kwargs):
        raise ShadowWorkerRefused("M742 has no real SMTP send implementation")
