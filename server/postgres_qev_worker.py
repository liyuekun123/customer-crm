"""Isolated worker orchestration, no production activation or real transport default."""
import os

from postgres_qev_gate import QEVEvidence, _replay_gate, replay_intents
from postgres_worker_preflight import missing_prerequisites
from postgres_worker_paths import private_directory
from qev_repository import QEVRepository
import quickemailverification_service as Q


def run_isolated(pool, *, configured_path, transport, mx_resolver, limit=4, only_email=None):
    # Explicit injected transports only; no production credential or endpoint discovery.
    if os.environ.get("CRM_TEST_MODE")!="1" or not callable(transport) or not callable(mx_resolver):
        raise PermissionError("Isolated QEV worker requires explicit test transports")
    root=private_directory(configured_path,allow_missing_leaf=True)
    targeted=Q.normalize(only_email) if only_email is not None else None
    if only_email is not None and not targeted:
        return {"ok":False,"reason":"invalid_specific_email","api_calls":0,"sent":False,"ai_called":False}
    with pool.transaction(read_only=True) as conn:
        QEVEvidence(conn)
        missing=missing_prerequisites(conn,"qev_gate")+missing_prerequisites(conn,"qev_worker")
        if missing:
            raise PermissionError("Missing isolated QEV worker privileges")
    replay_intents(pool,configured_path=root)
    with pool.worker_session() as session:
        from postgres_qev_receipt import ReceiptStore
        journal=ReceiptStore(pool,session)
        journal.replay()
        with session.transaction() as conn:
            repo=QEVRepository(conn,dialect="postgresql")
            repo.admission_lock()
            evidence=QEVEvidence(conn)
            seeded=Q._seed_existing_pending(conn,limit=30,repo=repo,
                admit=lambda addr:_replay_gate(conn,addr,None,None,repo=repo,evidence=evidence,root=root)) if Q.required() else 0
        return Q._run_worker_loop(session.transaction,
            lambda addr,stamp:Q._mx_session_phase(session,addr,resolver=mx_resolver,claim_stamp=stamp),
            seeded=seeded,limit=limit,targeted=targeted,key="synthetic-only",
            transport=transport,dialect="postgresql",evidence_factory=QEVEvidence,result_writer=journal.record)
