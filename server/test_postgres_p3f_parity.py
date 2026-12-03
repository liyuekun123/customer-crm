"""Stage 4 / P3-3F: FastAPI app, search, orchestrator, and remaining modules parity."""
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import database_access as DB_ACCESS
from database_runtime_factory import close_pg_pools, open_pg_connection
import db


def _find_pg_bin() -> Path | None:
    env_bin = os.environ.get("CRM_PG_BIN") or os.environ.get("CRM_PG_TEST_BIN")
    if env_bin:
        candidate = Path(env_bin)
        if (candidate / "initdb").is_file() and (candidate / "postgres").is_file():
            return candidate
    for parent in Path(__file__).resolve().parents:
        for rel in (
            Path("pg_rehearsal") / "pg17" / "install" / "bin",
            Path("runtime") / "pg_rehearsal" / "pg17" / "install" / "bin",
        ):
            candidate = parent / rel
            if (candidate / "initdb").is_file() and (candidate / "postgres").is_file():
                return candidate
    return None


def _psycopg_available() -> bool:
    try:
        import psycopg  # noqa: F401
        import psycopg_pool  # noqa: F401
        return True
    except ImportError:
        return False


def _seed_p3f_fixture(conn) -> None:
    stamp = "2026-12-01 10:00:00"
    conn.execute(
        "INSERT INTO crm_users(id,username,display_name,role,status,created_at) "
        "VALUES('usr_alex','alexli','Alex Li','admin','active',?) ON CONFLICT(id) DO NOTHING",
        (stamp,),
    )
    conn.execute(
        """INSERT INTO customers(id,name,domain,country,tz,owner_user_id,source_primary,status,priority,excluded,created_at,updated_at)
           VALUES('CUS-F1','Alpen Polymer GmbH','alpenpoly.de','Germany','Europe/Berlin','usr_alex','Manual','待跟进','A',0,?,?)""",
        (stamp, stamp),
    )
    conn.execute(
        """INSERT INTO customers(id,name,domain,country,tz,owner_user_id,source_primary,status,priority,excluded,created_at,updated_at)
           VALUES('CUS-F2','alpen polymer germany gmbh','alpenpoly.de','Germany','Europe/Berlin','usr_alex','Manual','待跟进','B',0,?,?)""",
        (stamp, stamp),
    )
    conn.execute(
        """INSERT INTO contacts(id,customer_id,name,role,role_class,email,verify_result,email_mx,verified_at,is_primary,is_do_not_send)
           VALUES('CON-F1','CUS-F1','Lukas Weber','Purchasing Head','采购','lukas@alpenpoly.de','通过',1,?,1,0)""",
        (stamp,),
    )
    conn.execute(
        """INSERT INTO products(code,name,category,cas,applications,aliases)
           VALUES('AO-1010','Antioxidant 1010','Antioxidants','6683-19-8','Polyolefins,PE,PP','Irganox 1010')
           ON CONFLICT(code) DO NOTHING""",
    )
    conn.execute(
        """INSERT INTO quotes(id,customer_id,product_code,product_name,price,currency,unit,qty,incoterm,created_at)
           VALUES('QUO-F1','CUS-F1','AO-1010','Antioxidant 1010',2450.0,'USD','MT',5,'CIF Hamburg',?)""",
        (stamp,),
    )


def _exercise_p3f(conn, *, env_patch=None, sqlite_path=None):
    import agent_execution_audit as EXEC_AUDIT
    import app as CRM_APP
    import company_runtime_scope as SCOPE
    import idempotency_contract_service as IDEMPOTENCY
    import migrate as MIGRATE
    import notification_service as NOTIFY
    import router_email as RE
    import search as SEARCH
    import services as SV
    import worker_orchestrator_service as ORCH

    with DB_ACCESS.begin_write(conn):
        _seed_p3f_fixture(conn)
        added_cols = MIGRATE.ensure_wanted_columns(conn, check_only=True)
        missing_tbls = MIGRATE.missing_expected_tables(conn)
        contract_report = IDEMPOTENCY.snapshot(conn=conn)
        NOTIFY.upsert_notification(
            conn,
            dedupe_key="p3f:test-notice",
            kind="system_notice",
            severity="info",
            title="P3-3F Fixture Notice",
            body="Dual engine parity check",
            customer_id="CUS-F1",
        )
        evt_id = "EVT-F1"
        conn.execute(
            """INSERT INTO events(id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,subject,body,outcome,related_products,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                evt_id,
                "CUS-F1",
                "CON-F1",
                "email",
                "out",
                "开发信",
                "2026-12-01 10:30:00",
                "Sample offer AO-1010",
                "Offering Antioxidant AO-1010 碳氢树脂稳定剂 with COA and TDS.",
                "已发送",
                "AO-1010",
                "2026-12-01 10:30:00",
            ),
        )
        SEARCH.index_events(conn, [evt_id])

    with ExitStack() as stack:
        if env_patch:
            stack.enter_context(patch.dict(os.environ, env_patch))
        if sqlite_path is not None:
            stack.enter_context(patch.object(db, "DB_PATH", sqlite_path))
            stack.enter_context(patch.object(SCOPE, "selected_db", return_value=sqlite_path))
            stack.enter_context(patch.object(RE.COMPANY_SCOPE, "selected_db", return_value=sqlite_path))
            stack.enter_context(patch.object(CRM_APP.COMPANY_SCOPE, "selected_db", return_value=sqlite_path))
        # Exercise real FastAPI routes without running background startup loops.
        with patch.object(CRM_APP, "_start_cutover_passive_workers", lambda: None), patch.object(
            CRM_APP, "_start_background_workers", lambda: None
        ), TestClient(CRM_APP.app, raise_server_exceptions=True) as client:
            stats_res = client.get("/api/stats").json()
            pulse_res = client.get("/api/ui-pulse").json()
            products_res = client.get("/api/products", params={"q": "1010"}).json()
            check_res = client.get("/api/products/check", params={"codes": "AO-1010,UNKNOWN-Z9"}).json()
            quotes_res = client.get("/api/quotes").json()
            events_ascii = client.get("/api/search", params={"q": "1010"}).json()
            events_cjk = client.get("/api/search", params={"q": "碳氢树脂"}).json()
            customers_res = client.get("/api/customers", params={"q": "Alpen"}).json()
            card_res = client.get("/api/customers/CUS-F1").json()
            timeline_res = client.get("/api/customers/CUS-F1/timeline").json()
            today_res = client.get("/api/today").json()
            shadow_res = client.get("/api/customers/CUS-F1/policy-v2-shadow").json()
            dismiss_post = client.post("/api/duplicates/dismiss", json={"a": "CUS-F1", "b": "CUS-F2"}).json()
            dismiss_list = client.get("/api/duplicates/dismissed").json()
            task_resp = client.post(
                "/api/customers/CUS-F1/tasks",
                json={"action": "Confirm TDS review", "kind": "action", "priority": "A"},
            )
            assert task_resp.status_code == 200, task_resp.text
            task_post = task_resp.json()
            task_patch = client.patch(
                f"/api/tasks/{task_post['task_id']}",
                json={"status": "done"},
            ).json()
            from zoneinfo import ZoneInfo
            import datetime as dt
            today_bj = dt.datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
            audit_res = EXEC_AUDIT.list_entries(conn, "usr_alex", day=today_bj, source="all")

            # Exercise worker_orchestrator_service with automation paused so external calls stay disabled
            stack.enter_context(patch.dict(os.environ, {"CRM_AUTOMATION_PAUSED": "1"}))
            stack.enter_context(
                patch.object(
                    ORCH.EMAIL_REPLY_SYNC,
                    "sync_once",
                    return_value={"ok": True, "checked": 0, "applied": 0},
                )
            )
            stack.enter_context(
                patch.object(
                    ORCH.EMAIL_BOUNCE_SYNC,
                    "sync_once",
                    return_value={"ok": True, "checked": 0, "applied": 0},
                )
            )
            stack.enter_context(
                patch.object(ORCH.EMAIL_RESULT_SYNC, "sync_all", return_value={"ok": True, "checked": 0})
            )
            orch_res = ORCH.run_once(limit=2, requested_by="orchestrator_background")

    with DB_ACCESS.read_snapshot(conn):
        orch_runs = conn.execute(
            "SELECT status, completed_steps FROM worker_orchestrator_runs WHERE id=?",
            (orch_res["run_id"],),
        ).fetchone()
        orch_steps = conn.execute(
            "SELECT COUNT(*) FROM worker_orchestrator_steps WHERE run_id=?",
            (orch_res["run_id"],),
        ).fetchone()[0]
        ascii_search = SEARCH.search(conn, "1010")
        cjk_search = SEARCH.search(conn, "碳氢树脂")

    return {
        "added_cols_empty": len(added_cols) == 0,
        "missing_tbls": missing_tbls,
        "idempotency_ok": bool(contract_report.get("contract_satisfied") if "contract_satisfied" in contract_report else contract_report.get("ok", not contract_report.get("schema_gaps"))),
        "idempotency_gaps": contract_report.get("schema_gaps", []),
        "stats_customers": stats_res["customers"],
        "stats_unread_notif": stats_res["notifications_unread"],
        "pulse_email": pulse_res["email_transport"]["queue_count"],
        "products_total": products_res["total"],
        "check_known": [x["code"] for x in check_res["known"]],
        "check_unknown": [x["input"] for x in check_res["unknown"]],
        "quotes_by_product": [(r["product_code"], r["currencies"]) for r in quotes_res["by_product"]],
        "search_ascii_ids": [x["event_id"] for x in events_ascii["items"]],
        "search_cjk_ids": [x["event_id"] for x in events_cjk["items"]],
        "search_direct_ids": ([x["event_id"] for x in ascii_search], [x["event_id"] for x in cjk_search]),
        "customers_total": customers_res["total"],
        "card_name": card_res["customer"]["name"],
        "timeline_count": len(timeline_res["events"]),
        "today_overdue_count": len(today_res["overdue"]),
        "shadow_read_only": shadow_res["read_only"],
        "dismiss_ok": dismiss_post["ok"],
        "dismiss_count": dismiss_list["total"],
        "task_created": bool(task_post.get("ok") and str(task_post.get("task_id", "")).startswith("TSK-")),
        "task_done": bool(task_patch.get("ok")),
        "audit_total": audit_res["total"],
        "orch_ok": orch_res["ok"],
        "orch_failed": [(s["name"], s.get("error") or s.get("result")) for s in orch_res.get("steps", []) if s.get("status") != "completed"],
        "orch_run": (orch_runs["status"], int(orch_runs["completed_steps"])),
        "orch_steps": int(orch_steps),
    }


@unittest.skipUnless(_psycopg_available() and _find_pg_bin() is not None, "PG 17 toolchain + psycopg required")
class DualEngineP3FParityTests(unittest.TestCase):
    def test_p3f_fastapi_search_and_orchestrator_parity(self):
        scripts_dir = str(Path(__file__).resolve().parent.parent / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import postgres_isolated_rehearsal as PG_CLUSTER
        from postgres_schema_installer import install_schema, provision_three_roles

        with tempfile.TemporaryDirectory(prefix="crm-p3f-sqlite-") as tmp:
            sqlite_path = os.path.join(tmp, "crm.sqlite")
            with patch.dict(os.environ, {"CRM_DB_ENGINE": "sqlite"}):
                s_conn = db.get_conn(sqlite_path)
                try:
                    db.init_db(s_conn)
                    import postgres_extra_ddl
                    postgres_extra_ddl.apply(s_conn)
                    sqlite_out = _exercise_p3f(
                        s_conn,
                        env_patch={"CRM_DB_ENGINE": "sqlite"},
                        sqlite_path=sqlite_path,
                    )
                finally:
                    s_conn.close()

        pg_bin = _find_pg_bin()
        assert pg_bin is not None
        with PG_CLUSTER.cluster(pg_bin) as root:
            with closing(PG_CLUSTER.PG.connect(root)) as admin:
                with admin.transaction():
                    admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
                    passwords = provision_three_roles(admin)
                    admin.execute("GRANT CREATE ON DATABASE postgres TO crm_migrator")
            with patch.dict(
                os.environ,
                {
                    "CRM_DB_ENGINE": "postgresql",
                    "CRM_PG_HOST": str(root / "socket"),
                    "CRM_PG_PORT": str(PG_CLUSTER.PG.PORT),
                    "CRM_PG_DATABASE": "postgres",
                    "CRM_PG_USER": "crm_migrator",
                    "CRM_PG_PASSWORD": passwords["crm_migrator"],
                    "CRM_PG_SCHEMA": "crm_p3f_test",
                },
            ):
                m_conn = open_pg_connection()
                try:
                    with DB_ACCESS.begin_write(m_conn):
                        install_schema(
                            m_conn,
                            schema="crm_p3f_test",
                            owner_role="crm_migrator",
                            app_role="crm_app",
                            readonly_role="crm_readonly",
                            apply_three_roles=True,
                        )
                finally:
                    m_conn.close()
                    close_pg_pools()

            pg_env = {
                "CRM_DB_ENGINE": "postgresql",
                "CRM_PG_HOST": str(root / "socket"),
                "CRM_PG_PORT": str(PG_CLUSTER.PG.PORT),
                "CRM_PG_DATABASE": "postgres",
                "CRM_PG_USER": "crm_app",
                "CRM_PG_PASSWORD": passwords["crm_app"],
                "CRM_PG_SCHEMA": "crm_p3f_test",
            }
            with patch.dict(os.environ, pg_env):
                try:
                    p_conn = db.get_conn()
                    try:
                        db.init_db(p_conn)
                        pg_out = _exercise_p3f(p_conn, env_patch=pg_env)
                    finally:
                        p_conn.close()
                finally:
                    close_pg_pools()

        self.maxDiff = None
        self.assertEqual(pg_out, sqlite_out)
        self.assertTrue(pg_out["idempotency_ok"])
        self.assertEqual(pg_out["search_ascii_ids"], ["EVT-F1"])
        self.assertEqual(pg_out["search_cjk_ids"], ["EVT-F1"])
        self.assertEqual(pg_out["quotes_by_product"], [("AO-1010", "USD")])
        self.assertEqual(pg_out["dismiss_count"], 1)
        self.assertTrue(pg_out["task_created"])
        self.assertTrue(pg_out["orch_ok"])
