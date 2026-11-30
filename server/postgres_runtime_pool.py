"""P3-2 PostgreSQL runtime contract, private rehearsal only.

Each pool is bound to one authenticated login and schema. No production DSN,
SQLite fallback, SQL rewriting, transaction replay, or external actions.
"""
from contextlib import contextmanager
from pathlib import Path
import os
import stat

from postgres_rehearsal_adapter import PORT, DATABASE, row_factory

ROLES={
    "p3_alice":"p3_security","p3_iris":"p3_security",
    "p3_business_alice":"p3_business","p3_business_iris":"p3_business",
    "usr_p3_manual_a":"p3_manual","usr_p3_manual_b":"p3_manual",
    "p3_evidence_reader":"p3_evidence",
    "p3_approval_writer":"p3_evidence",
    "p3_approval_authorizer":"p3_evidence",
    "p3_session_authorizer":"p3_evidence",
    "p3_worker_ledger":"p3_worker",
    "p3_task_claim":"p3_task_claim",
    "p3_notification_recovery":"p3_worker",
    "p3_task_context_reader":"p3_task_claim",
    "p3_prospect_score":"p3_prospect",
    "p3_prospect_discovery":"p3_prospect",
    "p3_qev_ledger":"p3_prospect",
    "p3_qev_worker":"p3_prospect",
    "p3_procurement_admission":"p3_prospect",
    "p3_qev_recovery":"p3_prospect",
    "p3_qev_purpose":"p3_prospect",
    "p3_qev_purpose_seed":"p3_prospect",
    "p3_qev_draft_reader":"p3_prospect",
    "p3_first_touch_dependency":"p3_prospect",
    "p3_intake_dependency":"p3_prospect",
    "p3_intake_research_claim":"p3_prospect",
    "p3_intake_research_result":"p3_prospect",
    "p3_qev_prewrite":"p3_prospect",
    "p3_qev_draft_claim":"p3_prospect",
    "p3_qev_draft_swap":"p3_prospect",
    "p3_provider_audit":"p3_prospect",
    "p3_identity_reader":"p3_evidence",
    "p3_cdc_replica":"p3_cdc",
    "p3_budget_worker":"p3_budget","p3_budget_config":"p3_budget",
    "p3_config":"p3_security","p3_queue_a":"p3_qa","p3_queue_b":"p3_qb",
}


class OutcomeUnknown(RuntimeError):
    """Commit transport failed: reconcile durable evidence; never replay."""


PROCUREMENT_WORKER_LOCK=76431006
PROCUREMENT_BUDGET_LOCK=76431008


@contextmanager
def _transaction_on(conn,*,read_only=False):
    body_finished=False
    try:
        with conn.transaction():
            if read_only:
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            else:
                conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED READ WRITE")
            yield conn
            body_finished=True
    except BaseException as exc:
        if body_finished and (conn.broken or error_kind(exc) in {"connection_lost","statement_outcome_unknown"}):
            raise OutcomeUnknown("Commit outcome unknown; reconcile, do not retry") from exc
        raise


class _WorkerSession:
    """Isolated connection lease; never changes backend or retries work."""
    def __init__(self,conn):
        self._conn=conn
        self._active=True
        self._budget_lock_active=False

    @contextmanager
    def procurement_budget_lock(self,conn):
        """Original shared procurement mutex across short transactions."""
        from psycopg.pq import TransactionStatus
        if conn is not self._conn or not self._active or conn.closed or conn.broken:
            raise RuntimeError("Procurement budget session unavailable")
        if self._budget_lock_active or conn.info.transaction_status!=TransactionStatus.IDLE:
            raise RuntimeError("Procurement budget lock requires an idle worker session")
        from approval_repository import PostgresApprovalRepository
        with self.transaction(read_only=True) as c:
            if c.execute("SELECT session_user::text").fetchone()[0]=="p3_procurement_admission":
                from postgres_procurement_admission import BudgetConfig
                from postgres_qev_gate import ProcurementAdmissionEvidence
                store=BudgetConfig(c,ProcurementAdmissionEvidence(c))
            else:
                store=PostgresApprovalRepository(c)
            with store.snapshot():
                configured=store.configured()
        if not configured:
            yield True
            return
        held=False
        try:
            held=bool(conn.execute("SELECT pg_catalog.pg_try_advisory_lock(%s)",(PROCUREMENT_BUDGET_LOCK,)).fetchone()[0])
            self._budget_lock_active=held
            yield held
        finally:
            self._budget_lock_active=False
            if held:
                try:
                    if conn.closed or conn.broken or conn.info.transaction_status!=TransactionStatus.IDLE:
                        raise RuntimeError("Procurement budget lock session lost")
                    if not conn.execute("SELECT pg_catalog.pg_advisory_unlock(%s)",(PROCUREMENT_BUDGET_LOCK,)).fetchone()[0]:
                        raise RuntimeError("Procurement budget lock lost")
                except BaseException:
                    self._active=False
                    conn.close()
                    raise

    @contextmanager
    def transaction(self,*,read_only=False):
        from psycopg.pq import TransactionStatus
        if not self._active or self._conn.closed or self._conn.broken:
            raise RuntimeError("Worker session unavailable")
        if self._conn.info.transaction_status!=TransactionStatus.IDLE:
            raise RuntimeError("Worker transaction already active")
        try:
            with _transaction_on(self._conn,read_only=read_only) as conn:
                yield conn
        except BaseException as exc:
            if isinstance(exc,OutcomeUnknown) or self._conn.broken or self._conn.closed:
                self._active=False
            raise


def error_kind(exc):
    from psycopg import OperationalError
    from psycopg_pool import PoolTimeout, TooManyRequests
    if isinstance(exc,OutcomeUnknown):return "commit_unknown"
    if isinstance(exc,(PoolTimeout,TooManyRequests)):return "pool_capacity"
    code=getattr(exc,"sqlstate",None) or ""
    if code in {"40001","40P01"}:return "transaction_conflict"
    if code=="55P03":return "lock_timeout"
    if code=="57014":return "statement_cancelled"
    if code=="25006":return "read_only_violation"
    if code=="40003":return "statement_outcome_unknown"
    if code=="42501":return "permission_denied"
    if code.startswith("23"):return "constraint"
    if code.startswith("08") or code in {"57P01","57P02","57P03"} or isinstance(exc,OperationalError):
        return "connection_lost"
    return "other"


def endpoint(root,role,password):
    if role not in ROLES or not password:raise ValueError("Explicit rehearsal role/password required")
    path=Path(root).resolve()
    if any(os.getenv(k) for k in ("PGHOSTADDR","PGSERVICE","PGSERVICEFILE")):
        raise RuntimeError("Ambient libpq endpoint overrides refused")
    if (os.environ.get("CRM_TEST_MODE")!="1" or path.parent!=Path("/tmp").resolve()
        or not path.name.startswith("crm-pg-rehearsal-")
        or path.stat().st_uid!=os.getuid() or stat.S_IMODE(path.stat().st_mode)&0o077
        or not (path/"REHEARSAL_ONLY").is_file()
        or any((path/n).is_symlink() for n in ("REHEARSAL_ONLY","socket","data"))):
        raise RuntimeError("Private rehearsal endpoint required")
    return path,dict(host=str(path/"socket"),port=PORT,dbname=DATABASE,user=role,password=password,
                     connect_timeout=3,autocommit=True,row_factory=row_factory,prepare_threshold=None,
                     options="-c statement_timeout=20000 -c lock_timeout=20000")


class RuntimePool:
    def __init__(self,root,role,password,*,min_size=1,max_size=4,timeout=2,max_waiting=8):
        from psycopg_pool import ConnectionPool
        from psycopg import sql
        if not 0<=min_size<=max_size<=12 or max_size<1 or not 0<timeout<=10 or not 1<=max_waiting<=100:
            raise ValueError("Invalid pool bounds")
        self.root,kwargs=endpoint(root,role,password)
        self.role=role
        self.schema=ROLES[role]
        def configure(conn):
            row=conn.execute("SELECT current_database(),session_user,current_user,inet_server_addr()").fetchone()
            if tuple(row)!=(DATABASE,role,role,None):raise RuntimeError("Unexpected session identity")
            # Non-superuser cannot read data_directory on all versions.
            # Trusted socket directory is checked before connect.
            conn.execute(sql.SQL("SET search_path TO pg_catalog, {}, pg_temp").format(sql.Identifier(self.schema)))
            conn.execute("SET TIME ZONE 'UTC'")
            conn.execute("SET statement_timeout='20s'")
            conn.execute("SET lock_timeout='20s'")
            conn.execute("SET idle_in_transaction_session_timeout='20s'")
        def reset(conn):
            # DISCARD ALL releases session advisory locks, temp state,
            # session settings, LISTENs, etc. Disable client prepare cache.
            conn.execute("DISCARD ALL")
            configure(conn)
        self._pool=ConnectionPool(kwargs=kwargs,min_size=min_size,max_size=max_size,timeout=timeout,
            max_waiting=max_waiting,max_lifetime=900,max_idle=60,reconnect_timeout=5,
            num_workers=1,open=False,configure=configure,reset=reset,
            check=ConnectionPool.check_connection,name=role)
    def __enter__(self):
        try:self._pool.open(wait=True,timeout=5)
        except BaseException:
            self._pool.close()
            raise
        return self
    def __exit__(self,*exc):self._pool.close()
    def stats(self):return self._pool.get_stats()
    @contextmanager
    def transaction(self,*,read_only=False):
        # Raw cursor use only within a repository-owned transaction; callers
        # must not issue COMMIT/ROLLBACK or transaction control themselves.
        conn=self._pool.getconn()
        try:
            with _transaction_on(conn,read_only=read_only) as leased:
                yield leased
        finally:self._pool.putconn(conn)

    @contextmanager
    def worker_session(self):
        """Lease one backend across explicit short transactions.

        Rehearsal only. No business authorization, automatic transaction
        replay, replacement connection or session-wide mutex.
        """
        conn=self._pool.getconn()
        session=_WorkerSession(conn)
        try:
            yield session
        finally:
            session._active=False
            self._pool.putconn(conn)

    @contextmanager
    def procurement_worker_session(self):
        """Candidate cross-transaction mutex for original procurement Worker.

        Isolated rehearsal only; not authorization to run business operations.
        A busy lock yields None, as the original nonblocking file lock does.
        No open transaction during a gap between transactions.
        """
        conn=self._pool.getconn()
        session=None
        held=False
        try:
            held=bool(conn.execute("SELECT pg_catalog.pg_try_advisory_lock(%s)",(PROCUREMENT_WORKER_LOCK,)).fetchone()[0])
            if held:session=_WorkerSession(conn)
            yield session
        finally:
            if session is not None:session._active=False
            try:
                if held and not conn.closed and not conn.broken:
                    if not conn.execute("SELECT pg_catalog.pg_advisory_unlock(%s)",(PROCUREMENT_WORKER_LOCK,)).fetchone()[0]:
                        raise RuntimeError("Procurement worker lock lost")
            except BaseException:
                # Never return a session with ambiguous ownership to the pool.
                conn.close()
                raise
            finally:
                self._pool.putconn(conn)
