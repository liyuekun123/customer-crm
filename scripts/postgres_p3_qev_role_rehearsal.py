"""Isolated QEV ledger role candidate, not full Worker or production grants."""
import argparse
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import secrets
from unittest.mock import patch

from postgres_isolated_rehearsal import cluster, PG
from postgres_catalog_shape import verify_shape, source_catalog
from database_runtime_factory import open_runtime
from postgres_worker_preflight import missing_prerequisites
from qev_repository import QEVRepository
import quickemailverification_service as QEV

ROLE = "p3_qev_ledger"
SCHEMA = "p3_prospect"
STAMP = "2026-11-30 10:00:00"

# Only the original queue, MX and paid-attempt ledger operations.
# No customer/contact, evidence-gate, approval or outbound authority.
GRANTS = {
    "crm_qev_verifications": {
        "SELECT": None,
        "INSERT": "email,status,next_due_at,updated_at",
        "UPDATE": "status,verdict,reason,safe_to_send,accept_all,role_email,disposable,suggestion,checked_at,valid_until,next_due_at,attempts,last_error,updated_at",
    },
    "crm_qev_api_audit": {
        "SELECT": "id,email,requested_at,result,reason,status_code",
        "INSERT": "email,requested_at,result",
        "UPDATE": "result,reason,status_code",
    },
    "crm_qev_api_evidence": {
        "SELECT": "audit_id,provider_verdict,safe_to_send,accept_all,role_email,disposable,provider_reason,technical_error,completed_at",
        "INSERT": "audit_id,provider_verdict,safe_to_send,accept_all,role_email,disposable,provider_reason,technical_error,completed_at",
    },
    "crm_qev_mx_domains": {
        "SELECT": "domain,mx_status,record_count,checked_at,valid_until",
        "INSERT": "domain,mx_status,record_count,checked_at,valid_until",
        "UPDATE": "mx_status,record_count,checked_at,valid_until",
    },
    "crm_qev_mx_audit": {
        "INSERT": "email,domain,checked_at,mx_status,source,provider_skipped",
    },
}


def install_fixture_role(admin, root, password, *, role=ROLE, grants=GRANTS):
    from psycopg import sql
    # Recheck the private cluster identity before any role/privilege mutation.
    root = Path(root).resolve()
    if (os.environ.get("CRM_TEST_MODE") != "1" or root.parent != Path("/tmp").resolve()
            or not root.name.startswith("crm-pg-rehearsal-")
            or not (root / "REHEARSAL_ONLY").is_file()):
        raise RuntimeError("Private rehearsal cluster required")
    identity = admin.execute("SELECT current_database(),session_user,current_user,current_setting('data_directory'),inet_server_addr()").fetchone()
    if tuple(identity) != (PG.DATABASE, PG.ROLE, PG.ROLE, str(root / "data"), None):
        raise RuntimeError("Unexpected rehearsal administrator identity")
    with admin.transaction():
        admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        admin.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}").format(sql.Identifier(role), sql.Literal(password)))
        admin.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(sql.Identifier(SCHEMA), sql.Identifier(role)))
        for table, operations in grants.items():
            for operation, columns in operations.items():
                clause = (sql.SQL(" ({})").format(sql.SQL(",").join(map(sql.Identifier, columns.split(","))))
                          if columns else sql.SQL(""))
                admin.execute(sql.SQL("GRANT {}{} ON {} TO {}").format(
                    sql.SQL(operation), clause, sql.Identifier(SCHEMA, table), sql.Identifier(role)))


def run(admin, root, source):
    from psycopg import errors
    report = verify_shape(admin, extended=True, schema=SCHEMA, keep=True, source_path=source)
    contract, _, _ = source_catalog(source_path=source)
    contract["active_task_reservations"] = [
        {"name": "task_id", "type": "text", "pk": 1, "notnull": True},
        {"name": "channel", "type": "text", "pk": 0, "notnull": True},
        {"name": "outbox_id", "type": "text", "pk": 0, "notnull": True},
    ]
    password = secrets.token_urlsafe(32)
    install_fixture_role(admin, root, password)
    checks = 0
    addr = "fixture@qev-role.example"
    with patch.dict(os.environ, {"CRM_DB_ENGINE": "postgresql"}), open_runtime(
            postgres_root=root, postgres_role=ROLE, postgres_password=password,
            postgres_schema_contract=contract, max_size=1) as pool:
        with pool.transaction(read_only=True) as c:
            assert tuple(c.execute("SELECT session_user,current_user,current_setting('transaction_read_only')").fetchone()) == (ROLE, ROLE, "on")
            checks += 1
            assert not any(c.execute("SELECT rolsuper,rolcreaterole,rolcreatedb,rolbypassrls,rolinherit FROM pg_roles WHERE rolname=current_user").fetchone())
            checks += 1
            missing = missing_prerequisites(c, "qev")
            assert set(missing) == {("crm_intake_trial_jobs", "SELECT", col) for col in ("customer_id", "contact_id", "stage", "outbox_id", "last_error")}
            checks += 1
        with pool.transaction() as c:
            repo = QEVRepository(c, dialect="postgresql")
            repo.admission_lock()
            repo.query("gate_queue_new", addr, STAMP, STAMP)
            assert QEV._select_due(c, STAMP, STAMP, addr, repository=repo)["email"] == addr
            checks += 1
            repo.query("mx_claim", STAMP, addr)
        with pool.worker_session() as session, patch.object(QEV, "_now", return_value=datetime.fromisoformat(STAMP)):
            assert QEV._mx_session_phase(session, addr, resolver=lambda _: ("ok", 2)) == "ok"
            checks += 1
            def no_dns(_):
                raise AssertionError("MX cache should be reused")
            assert QEV._mx_session_phase(session, "second@qev-role.example", resolver=no_dns) == "ok"
            checks += 1
        with pool.transaction() as c:
            repo = QEVRepository(c, dialect="postgresql")
            repo.admission_lock()
            assert repo.query("daily_used", STAMP[:10] + " 00:00:00").fetchone()[0] == 0
            checks += 1
            attempt = QEV._persist_api_reservation(c, addr, STAMP, repository=repo)
            assert attempt > 0
            checks += 1
        with pool.transaction(read_only=True) as c:
            repo = QEVRepository(c, dialect="postgresql")
            assert repo.query("verification", addr).fetchone()["status"] == "verifying"
            checks += 1
            assert QEV._select_due(c, STAMP, STAMP, addr, repository=repo) is None
            checks += 1
            assert QEV.attempt_policy(c, addr, repository=repo)["retryable"] is False
            checks += 1
        status, reason, evidence = QEV._interpret({"success": True, "email": addr, "result": "valid", "safe_to_send": True, "accept_all": False, "disposable": False, "role": False, "reason": "fixture"}, addr)
        with patch.object(QEV, "_now", return_value=datetime.fromisoformat(STAMP)):
            QEV._save_api_result_transaction(pool.transaction, addr, attempt, status, reason, evidence, 200, {"technical_attempts": 0}, dialect="postgresql")
        with pool.transaction(read_only=True) as c:
            repo = QEVRepository(c, dialect="postgresql")
            row = repo.query("verification", addr.upper()).fetchone()
            assert row["verdict"] == "valid" and row["attempts"] == 1
            checks += 1
            assert QEV._attempt_evidence(c, attempt, repository=repo)["provider_verdict"] == "valid"
            checks += 1
            assert repo.query("daily_used", STAMP[:10] + " 00:00:00").fetchone()[0] == 1
            checks += 1
        rollback_addr = "rollback@qev-role.example"
        try:
            with pool.transaction() as c:
                repo = QEVRepository(c, dialect="postgresql")
                repo.admission_lock()
                repo.query("gate_queue_new", rollback_addr, STAMP, STAMP)
                repo.query("mx_claim", STAMP, rollback_addr)
                QEV._persist_api_reservation(c, rollback_addr, STAMP, repository=repo)
                raise ValueError("rollback fixture")
        except ValueError as exc:
            assert str(exc) == "rollback fixture"
        with pool.transaction(read_only=True) as c:
            repo = QEVRepository(c, dialect="postgresql")
            assert repo.query("verification", rollback_addr).fetchone() is None
            checks += 1
            assert repo.query("daily_used", STAMP[:10] + " 00:00:00").fetchone()[0] == 1
            checks += 1
        for statement in (
            "SELECT * FROM contacts",
            "SELECT * FROM customers",
            "SELECT * FROM provider_call_audit",
            "SELECT * FROM email_outbox",
            "SELECT * FROM crm_intake_trial_jobs",
            "UPDATE crm_qev_verifications SET email='changed@example.invalid'",
            "UPDATE crm_qev_api_audit SET email='changed@example.invalid'",
            "UPDATE crm_qev_api_evidence SET provider_verdict='invalid'",
            "DELETE FROM crm_qev_api_audit",
            "DELETE FROM crm_qev_api_evidence",
            "UPDATE crm_qev_mx_audit SET source='changed'",
            "CREATE TABLE p3_prospect.unauthorized(id int)",
            "SET ROLE " + PG.ROLE,
        ):
            try:
                with pool.transaction() as c:
                    c.execute(statement)
            except errors.InsufficientPrivilege:
                checks += 1
            else:
                raise AssertionError("Unexpected role permission: " + statement)
    assert pool._pool.closed
    checks += 1
    print(json.dumps({"qev_ledger_role_checks": checks, "ordinary_tables": report["ordinary_tables"],
                      "production_rows_loaded": 0, "real_external_calls": 0,
                      "full_worker_ready": False}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, required=True)
    parser.add_argument("--schema-source", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__:
        parser.error("Assertions required")
    with cluster(args.bin) as root, closing(PG.connect(root)) as admin:
        run(admin, root, args.schema_source)


if __name__ == "__main__":
    main()
