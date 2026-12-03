"""Stage 7 (P3-5/P3-6) synthetic full-schema SQLite -> PostgreSQL migration & reconciliation tests.

Verifies without touching production data:
1. Frozen `luoke_crm.db` and unauthorized live `lanjing_crm.db` are strictly refused.
2. Full-schema synthetic SQLite source (including self-referential `customers.merged_into`,
   cyclic `sales_opportunities` <-> `quotes` <-> `tasks`, RFC email thread headers &
   attachment paths, active `email_outbox`/`whatsapp_outbox` reservations, `change_log`
   AUTOINCREMENT high-water marks, and non-sequential display IDs like `CUS-0042`)
   migrates cleanly via `migrate_sqlite_to_postgres`.
3. Post-migration reconciliation verifies 100% table coverage (158 tables), exact row counts,
   canonical SHA-256 content digests across every table, validated FK/CHECK constraints,
   and `active_task_reservations` parity.
4. Post-cutover runtime under `crm_app` allocates `CUS-0043` (`display_id_counters` HWM),
   continues `change_log.id` above `sqlite_sequence` HWM, serves FastAPI HTTP endpoints
   with intact thread headers & attachment metadata, and completes 12/12 Orchestrator steps.
"""
from __future__ import annotations

from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = str(Path(__file__).resolve().parent.parent / "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import database_access as DB_ACCESS
from database_runtime_factory import close_pg_pools, open_pg_connection
import db
import migrate_sqlite_to_postgres as MIGRATOR


def _find_pg_bin() -> Path | None:
    env_bin = os.environ.get("PG_BIN")
    if env_bin and (Path(env_bin) / "initdb").exists():
        return Path(env_bin)
    for base in Path(__file__).resolve().parents:
        cand = base / "runtime" / "pg_rehearsal" / "pg17" / "install" / "bin"
        if (cand / "initdb").exists():
            return cand
    return None


def _psycopg_available() -> bool:
    try:
        import psycopg  # noqa: F401
        import psycopg_pool  # noqa: F401
        return True
    except ImportError:
        return False


def _populate_synthetic_full_schema(sqlite_path: Path) -> None:
    from postgres_schema_installer import build_reference_sqlite

    build_reference_sqlite(sqlite_path)
    conn = sqlite3.connect(str(sqlite_path))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        with conn:
            # Self-referencing customers (CUS-0005 merged_into CUS-0042 — forward reference!)
            conn.execute(
                """INSERT INTO customers(id, name, norm_name, domain, country, tz, priority, owner_user_id, status, excluded, created_at, updated_at)
                   VALUES
                   ('CUS-0042', 'Bavaria Masterbatch GmbH', 'bavaria masterbatch gmbh', 'bavaria-mb.de', 'Germany', 'Europe/Berlin', 'A', 'usr_alex', '已报价', 0, '2026-11-10 09:00:00', '2026-12-01 15:00:00'),
                   ('CUS-0005', 'Bavaria Old Branch', 'bavaria old branch', 'old.bavaria-mb.de', 'Germany', 'Europe/Berlin', 'C', 'usr_alex', '不再开发', 1, '2026-10-01 09:00:00', '2026-11-10 09:05:00')"""
            )
            conn.execute("UPDATE customers SET merged_into='CUS-0042', exclude_reason='合并至主档案' WHERE id='CUS-0005'")

            conn.execute(
                """INSERT INTO contacts(id, customer_id, name, role, role_class, email, whatsapp, is_primary, verify_result, email_mx, is_do_not_send)
                   VALUES('CON-0019', 'CUS-0042', 'ukas Weber', 'Head of Purchasing', '采购', 'weber@bavaria-mb.de', '+491718889999', 1, '通过', 1, 0)"""
            )

            # Cyclic FKs: sales_opportunities <-> tasks <-> events <-> quotes
            conn.execute(
                """INSERT INTO sales_opportunities(id, customer_id, title, stage, owner, product_codes_json, created_at, updated_at)
                   VALUES('OPP-0007', 'CUS-0042', 'AO-1010 Annual Tender', 'quote_sample', 'usr_alex', '["AO-1010"]', '2026-11-15 10:00:00', '2026-12-01 15:00:00')"""
            )
            conn.execute(
                """INSERT INTO events(id, customer_id, contact_id, channel, direction, event_type, subject, body, attachments, related_products, occurred_at_bj)
                   VALUES('EVT-0088', 'CUS-0042', 'CON-0019', 'email', 'out', '报价', 'Offer: AO-1010', 'FOB Qingdao USD 8.60/kg', '["attachments/CUS-0042/TDS_AO-1010.pdf"]', 'AO-1010', '2026-12-01 14:30:00')"""
            )
            conn.execute(
                """UPDATE activity_attribution SET execution_actor='usr_alex', attribution_method='explicit_sender_binding'
                   WHERE event_id='EVT-0088'"""
            )
            conn.execute(
                """INSERT INTO quotes(id, customer_id, event_id, opportunity_id, product_code, product_name, price, currency, unit, incoterm, qty, created_at)
                   VALUES('QUO-0012', 'CUS-0042', 'EVT-0088', 'OPP-0007', 'AO-1010', 'Antioxidant 1010', 8.60, 'USD', 'kg', 'FOB', '20 MT', '2026-12-01')"""
            )
            conn.execute(
                """INSERT INTO tasks(id, customer_id, opportunity_id, action, status, kind, priority, due_date, is_send, requires_approval, assigned_user_id, created_at, updated_at)
                   VALUES
                   ('TSK-0030', 'CUS-0042', 'OPP-0007', '跟进报价反馈', 'open', 'action', 'A', '2026-12-05 16:00', 1, 1, 'usr_alex', '2026-12-01 15:00:00', '2026-12-01 15:00:00'),
                   ('TSK-0031', 'CUS-0042', 'OPP-0007', 'WhatsApp提醒查收报价', 'open', 'action', 'B', '2026-12-06 16:00', 1, 1, 'usr_alex', '2026-12-01 15:05:00', '2026-12-01 15:05:00')"""
            )

            # Active email_outbox (with RFC thread headers & attachments) + active whatsapp_outbox on distinct tasks
            refs_json = json.dumps(["<init-001@bavaria-mb.de>", "<reply-002@lanjingchemical.com>"])
            atts_json = json.dumps([{"name": "TDS_AO-1010.pdf", "stored_relpath": "email_attachments/CUS-0042/TDS_AO-1010.pdf"}])
            conn.execute(
                """INSERT INTO email_outbox(id, customer_id, contact_id, task_id, to_addr, subject, body_text, in_reply_to, references_json, attachments_json, send_at_beijing, status, approval_status, content_hash, sales_owner_user_id, created_at, updated_at)
                   VALUES('EML-0025', 'CUS-0042', 'CON-0019', 'TSK-0030', 'weber@bavaria-mb.de', 'Re: Offer: AO-1010', '> Previous quote\n\nDear Weber, checking in.', '<reply-002@lanjingchemical.com>', ?, ?, '2026-12-05 16:00:00', 'awaiting_approval', 'awaiting_approval', 'hash_eml_25', 'usr_alex', '2026-12-01 15:10:00', '2026-12-01 15:10:00')""",
                (refs_json, atts_json),
            )
            conn.execute(
                """INSERT INTO whatsapp_outbox(id, customer_id, contact_id, task_id, recipient_name, phone_e164, message, send_at_beijing, status, approval_status, content_hash, created_at, updated_at)
                   VALUES('WAO-0009', 'CUS-0042', 'CON-0019', 'TSK-0031', 'Lukas Weber', '+491718889999', 'Hi Lukas, sent AO-1010 quote via email from China.', '2026-12-06 16:00', 'awaiting_approval', 'awaiting_approval', 'hash_wao_9', '2026-12-01 15:12:00', '2026-12-01 15:12:00')"""
            )

            # Advance change_log AUTOINCREMENT and delete highest row so sqlite_sequence > MAX(id)!
            conn.execute(
                """INSERT INTO change_log(id, entity, entity_id, field, old_value, new_value, actor, reason, changed_at)
                   VALUES
                   (50, 'customers', 'CUS-0042', 'status', '待开发', '已报价', 'usr_alex', 'Sent quote', '2026-12-01 14:30:00'),
                   (95, 'customers', 'CUS-0042', 'notes', '', 'temp', 'usr_alex', 'Deleted later', '2026-12-01 14:35:00')"""
            )
            conn.execute("DELETE FROM change_log WHERE id=95")

            # Scraped HTML text containing embedded NUL bytes (mirrors real lanjing_crm.db finding)
            conn.execute(
                """INSERT INTO prospect_candidates(id, company_name, normalized_name, domain, country, description, discovery_status, created_at, updated_at)
                   VALUES('PRO-NUL-1', 'Scraped Co', 'scraped co', 'scraped.example', 'Germany', ?, 'rejected', '2026-12-01 10:00:00', '2026-12-01 10:00:00')""",
                ("Alpha\x00Beta\x00Gamma",),
            )
    finally:
        conn.close()


class MigrationSafetyUnitTests(unittest.TestCase):
    def test_luoke_and_unauthorized_production_paths_are_refused(self):
        with tempfile.TemporaryDirectory(prefix="crm-mig-guard-") as tmp:
            fake_luoke = Path(tmp) / "luoke_crm.db"
            fake_luoke.write_bytes(b"")
            with self.assertRaises(PermissionError):
                MIGRATOR.preflight_sqlite(fake_luoke, owner_authorized=True)

        prod_lanjing = Path(db.LANJING_PRODUCTION_DB_PATH)
        if prod_lanjing.exists():
            with self.assertRaises(PermissionError):
                MIGRATOR.preflight_sqlite(prod_lanjing, owner_authorized=False)


@unittest.skipUnless(_psycopg_available() and _find_pg_bin() is not None, "PG 17 toolchain + psycopg required")
class SyntheticFullSchemaMigrationTests(unittest.TestCase):
    def test_end_to_end_offline_migration_reconciliation_and_post_cutover_runtime(self):
        import postgres_isolated_rehearsal as PG_CLUSTER
        from postgres_schema_installer import provision_three_roles

        with tempfile.TemporaryDirectory(prefix="crm-p36-mig-") as tmp:
            src_sqlite = Path(tmp) / "synthetic_snapshot.db"
            _populate_synthetic_full_schema(src_sqlite)

            # Default preflight fails closed on embedded NUL bytes; explicit allow_nul_bytes reports exact hits
            with self.assertRaises(RuntimeError):
                MIGRATOR.preflight_sqlite(src_sqlite)
            pre = MIGRATOR.preflight_sqlite(src_sqlite, allow_nul_bytes=True)
            self.assertEqual(pre["quick_check"], "ok")
            self.assertEqual(pre["table_count"], 158)
            self.assertEqual(pre["nul_byte_hits"], {"prospect_candidates.description": 1})
            self.assertEqual(pre["sqlite_sequences"]["change_log"], 95)

            pg_bin = _find_pg_bin()
            assert pg_bin is not None
            with PG_CLUSTER.cluster(pg_bin) as root:
                with closing(PG_CLUSTER.PG.connect(root)) as admin:
                    with admin.transaction():
                        admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
                        passwords = provision_three_roles(admin)
                        admin.execute("GRANT CREATE ON DATABASE postgres TO crm_migrator")

                mig_env = {
                    "CRM_DB_ENGINE": "postgresql",
                    "CRM_PG_HOST": str(root / "socket"),
                    "CRM_PG_PORT": str(PG_CLUSTER.PG.PORT),
                    "CRM_PG_DATABASE": "postgres",
                    "CRM_PG_USER": "crm_migrator",
                    "CRM_PG_PASSWORD": passwords["crm_migrator"],
                    "CRM_PG_SCHEMA": "crm_migrated_test",
                }
                with patch.dict(os.environ, mig_env):
                    m_conn = open_pg_connection(schema="crm_migrated_test")
                    try:
                        report = MIGRATOR.migrate_sqlite_to_postgres(
                            src_sqlite,
                            m_conn,
                            schema="crm_migrated_test",
                            strip_nul_bytes=True,
                        )
                    finally:
                        m_conn.close()
                        close_pg_pools()

                self.assertTrue(report["ok"])
                self.assertEqual(report["copied_tables"], 158)
                self.assertEqual(report["nul_rows_sanitized"], 1)
                self.assertEqual(report["nul_bytes_stripped"], {"prospect_candidates.description": 2})
                self.assertTrue(report["verification"]["ok"])
                self.assertEqual(report["verification"]["row_mismatches"], [])
                self.assertEqual(report["verification"]["digest_mismatches"], [])
                self.assertEqual(report["verification"]["unvalidated_constraints"], 0)
                self.assertEqual(report["verification"]["active_task_reservations"], 2)
                self.assertEqual(report["display_hwms"]["customers"], 42)
                self.assertEqual(report["display_hwms"]["email_outbox"], 25)
                self.assertEqual(report["identity_hwms"]["change_log.id"], 95)

                # Verify readonly role can run verify_migration cleanly
                ro_env = {
                    **mig_env,
                    "CRM_PG_USER": "crm_readonly",
                    "CRM_PG_PASSWORD": passwords["crm_readonly"],
                }
                with patch.dict(os.environ, ro_env):
                    ro_conn = open_pg_connection(schema="crm_migrated_test", read_only=True)
                    try:
                        ro_ver = MIGRATOR.verify_migration(
                            src_sqlite,
                            ro_conn,
                            schema="crm_migrated_test",
                            strip_nul_bytes=True,
                        )
                        self.assertTrue(ro_ver["ok"])
                        cleaned_desc = ro_conn.execute(
                            "SELECT description FROM prospect_candidates WHERE id='PRO-NUL-1'"
                        ).fetchone()[0]
                        self.assertEqual(cleaned_desc, "AlphaBetaGamma")
                    finally:
                        ro_conn.close()
                        close_pg_pools()

                # Switch runtime to crm_app and verify post-cutover IDs, thread refs, HTTP & Orchestrator
                app_env = {
                    **mig_env,
                    "CRM_PG_USER": "crm_app",
                    "CRM_PG_PASSWORD": passwords["crm_app"],
                }
                with patch.dict(os.environ, app_env):
                    try:
                        c = db.get_conn()
                        try:
                            with DB_ACCESS.begin_write(c):
                                next_cid = db.IdGen(c, "customers", "CUS").next()
                                next_eid = db.IdGen(c, "email_outbox", "EML").next()
                                c.execute(
                                    """INSERT INTO change_log(entity, entity_id, field, old_value, new_value, actor, reason, changed_at)
                                       VALUES('customers', 'CUS-0042', 'notes', '', 'post-cutover', 'usr_alex', 'Cutover test', '2026-12-02 12:00:00')"""
                                )
                                new_cl_id = c.execute("SELECT MAX(id) FROM change_log").fetchone()[0]
                            self.assertEqual(next_cid, "CUS-0043")
                            self.assertEqual(next_eid, "EML-0026")
                            self.assertEqual(int(new_cl_id), 96)

                            mail = c.execute(
                                "SELECT in_reply_to, references_json, attachments_json FROM email_outbox WHERE id='EML-0025'"
                            ).fetchone()
                            self.assertEqual(mail["in_reply_to"], "<reply-002@lanjingchemical.com>")
                            self.assertEqual(len(json.loads(mail["references_json"])), 2)
                            self.assertEqual(
                                json.loads(mail["attachments_json"])[0]["stored_relpath"],
                                "email_attachments/CUS-0042/TDS_AO-1010.pdf",
                            )
                        finally:
                            c.close()

                        import app as APP_MOD
                        from fastapi.testclient import TestClient
                        import worker_orchestrator_service as ORCH

                        with TestClient(APP_MOD.app) as client:
                            card = client.get("/api/customers/CUS-0042").json()
                            self.assertEqual(card["customer"]["name"], "Bavaria Masterbatch GmbH")
                            tl = client.get("/api/customers/CUS-0042/timeline").json()
                            self.assertEqual(len(tl["events"]), 1)

                        with ExitStack() as stack:
                            stack.enter_context(
                                patch.object(ORCH.EMAIL_REPLY_SYNC, "sync_once", return_value={"ok": True, "checked": 0, "applied": 0})
                            )
                            stack.enter_context(
                                patch.object(ORCH.EMAIL_BOUNCE_SYNC, "sync_once", return_value={"ok": True, "checked": 0, "applied": 0})
                            )
                            stack.enter_context(
                                patch.object(ORCH.EMAIL_RESULT_SYNC, "sync_all", return_value={"ok": True, "checked": 0})
                            )
                            orch = ORCH.run_once(limit=2, requested_by="orchestrator_background")
                        self.assertTrue(orch["ok"])
                        self.assertEqual(len(orch["steps"]), 12)
                    finally:
                        close_pg_pools()


if __name__ == "__main__":
    unittest.main()
