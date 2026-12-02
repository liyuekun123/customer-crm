"""Isolated QEV evidence and original gate replay on the same transaction.

No approval authority, external calls, schema creation or production endpoint.
The QEV admission lock serializes QEV writers, not unrelated evidence writers.
"""
import approval_evidence_repository as E
from database_access import Statement
from postgres_rehearsal_adapter import require_transaction
from qev_repository import QEVRepository

ROLE = "p3_qev_worker"
TABLES = frozenset(("crm_qev_verifications", "email_outbox", "email_inbound",
                    "email_bounces", "email_temporary_delivery_failures",
                    "contacts", "crm_customer_intake", "change_log",
                    "customers", "crm_intake_trial_jobs", "crm_qev_api_audit"))
CONTACT_COLUMNS = ("id", "customer_id", "email", "name", "role", "source",
                   "notes", "verify_note", "verify_result", "is_do_not_send",
                   "email_mx", "verified_at")
READS = {
    "contacts": ",".join(CONTACT_COLUMNS),
    "customers": "id,excluded,merged_into,source_primary,status,exclude_reason",
    "crm_intake_trial_jobs": "customer_id,contact_id,stage,outbox_id,last_error",
    "email_outbox": "id,customer_id,to_addr,status,sent_at,smtp_message_id,smtp_status,delivery_status,last_bounce_at,review_held_at,send_at_beijing,updated_at",
    "email_inbound": "id,customer_id,from_addr,kind,match_status,received_at_bj,message_id,ai_ignored_at",
    "email_bounces": "recipient,match_status,bounced_at",
    "email_temporary_delivery_failures": "id,recipient,status_code,occurred_at,outbox_id",
    "crm_customer_intake": "id,notes,customer_id,status,source,created_at",
    "change_log": "id,entity,entity_id,field,actor,reason,new_value,evidence_json",
}
CONTACTS = {key: Statement(
    stmt.sqlite.replace("SELECT *", "SELECT " + ",".join(CONTACT_COLUMNS), 1),
    stmt.postgres_candidate.replace("SELECT *", "SELECT " + ",".join(CONTACT_COLUMNS), 1),
    stmt.parameters) for key, stmt in E.CONTACTS.items()}
STATEMENTS = (E.QEV, E.TEMPORARY, E.REPLY_AFTER, E.SENT, E.SENT_CUST, E.REPLY,
              E.REPLY_CUST, E.CONTACT_REPLY, E.CARD_ROWS, E.CARD_RECEIPT,
              E.PERMANENT_OUTBOX, *E.NEGATIVE.values(), *CONTACTS.values())


class QEVEvidence:
    """Narrow evidence port; deliberately does not inherit approval operations."""
    role = ROLE
    dialect = "postgresql"

    def __init__(self, conn):
        self.conn = conn
        self._check()
        self.tables(TABLES)

    def _check(self):
        require_transaction(self.conn)
        identity = self.conn.execute(
            "SELECT session_user::text,current_user::text,current_schema(),current_setting('transaction_isolation'),current_setting('transaction_read_only')"
        ).fetchone()
        # RuntimePool sets pg_catalog first in search_path; inspect visible
        # relations in tables() rather than relying on current_schema alone.
        if tuple(identity[:2]) != (self.role, self.role) or tuple(identity[3:]) not in (
                ("read committed", "off"), ("repeatable read", "on")):
            raise PermissionError("Isolated QEV evidence role and transaction required")

    def tables(self, names):
        self._check()
        if not set(names) <= TABLES:
            raise ValueError("Unknown QEV evidence relation")
        for name in names:
            row = self.conn.execute("""SELECT n.nspname,c.relkind FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                WHERE c.oid=pg_catalog.to_regclass(%s)""", (name,)).fetchone()
            if row is None or tuple(row) != ("p3_prospect", "r"):
                raise RuntimeError("Required isolated QEV evidence relation missing")
        return set(names)

    def available(self, table):
        return table in self.tables((table,))

    def execute(self, stmt, **values):
        self._check()
        if not any(stmt is allowed for allowed in STATEMENTS):
            raise PermissionError("Not a QEV evidence statement")
        sql, args = stmt.bind(values, dialect="postgresql")
        return self.conn.execute(sql, args)

    qev = E.EvidenceRepository.qev
    temporary = E.EvidenceRepository.temporary
    reply_after = E.EvidenceRepository.reply_after
    positive_sent = E.EvidenceRepository.positive_sent
    positive_reply = E.EvidenceRepository.positive_reply
    later_negative = E.EvidenceRepository.later_negative
    later_permanent_failure = E.EvidenceRepository.later_permanent_failure
    pending_signed_bounce = E.EvidenceRepository.pending_signed_bounce
    contact_reply = E.EvidenceRepository.contact_reply
    original_card = E.EvidenceRepository.original_card
    card_rows = E.EvidenceRepository.card_rows
    card_receipt = E.EvidenceRepository.card_receipt

    def exact_contacts(self, addr, cid, contact):
        return self.execute(CONTACTS[(bool(cid), bool(contact))], addr=addr,
            **({"cid": cid} if cid else {}), **({"contact": contact} if contact else {})).fetchall()


class ProcurementAdmissionEvidence(QEVEvidence):
    """Read-only QEV evidence for the independently authenticated procurement admission role."""
    role = "p3_procurement_admission"


class DependencyEvidence(QEVEvidence):
    role="p3_first_touch_dependency"


class IntakeDependencyEvidence(QEVEvidence):
    role="p3_intake_dependency"


class RecoveryEvidence(QEVEvidence):
    role = "p3_qev_recovery"


class PurposeRecoveryEvidence(RecoveryEvidence):
    role = "p3_qev_purpose"


class PurposeSeedEvidence(RecoveryEvidence):
    role = "p3_qev_purpose_seed"


class RecoveryDraftEvidence(RecoveryEvidence):
    role = "p3_qev_draft_reader"


class GenericPrewriteEvidence(RecoveryDraftEvidence):
    role = "p3_qev_prewrite"


class RecoveryClaimEvidence(RecoveryDraftEvidence):
    role = "p3_qev_draft_claim"


class RecoverySwapEvidence(RecoveryDraftEvidence):
    role = "p3_qev_draft_swap"


def replay_intents(pool, *, configured_path, limit=200):
    """Replay the original gate only after current exact identity validation.

    Keep every file on rollback or unknown commit. No implicit SQLite fallback.
    """
    import qev_durable_intents as I
    from postgres_worker_paths import private_directory
    root = private_directory(configured_path, allow_missing_leaf=True)
    with pool.transaction() as conn:
        evidence = QEVEvidence(conn)
        repo = QEVRepository(conn, dialect="postgresql")
        repo.admission_lock()
        if not root.exists():
            return 0
        done = I._process_batch(conn, root, limit, repository=repo, pg_evidence=evidence)
    return I._commit_and_remove(lambda: None, done)


def _replay_gate(conn, addr, cid, contact, *, repo, evidence, root):
    import qev_durable_intents as I
    import quickemailverification_service as Q
    from temporary_delivery_policy import cooldown
    if type(evidence) not in (QEVEvidence, RecoveryEvidence, PurposeRecoveryEvidence, DependencyEvidence, IntakeDependencyEvidence) or evidence.conn is not conn or repo.conn is not conn or not repo.index:
        raise PermissionError("QEV replay requires the isolated evidence role")
    evidence._check()
    if not Q.required():
        return {"allowed": True, "reason": "qev_not_enabled_for_company", "provider_called": False}
    now = Q._now().strftime("%Y-%m-%d %H:%M:%S")
    wait = cooldown(conn, addr, now, repository=evidence)
    if wait:
        return {"allowed": False, "provider_called": False, **wait}
    return Q._gate_after_cooldown(conn, addr, customer_id=cid, contact_id=contact,
        now=now, repo=repo, evidence=evidence,
        remember=lambda:I.remember(conn,addr,cid,contact,repository=repo,configured_path=root))
