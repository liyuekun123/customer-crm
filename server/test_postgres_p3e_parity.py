"""Dual-engine parity tests for P3-3E (Mail / 4193 boundary / WhatsApp / Identity)."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import db
import database_access as DB_ACCESS
from database_runtime_factory import close_pg_pools, open_pg_connection


def _find_pg_bin() -> Path | None:
    env_bin = os.environ.get("CRM_PG_BIN")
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


def _seed_p3e_fixture(conn) -> None:
    stamp = "2026-12-01 09:00:00"
    conn.execute(
        "INSERT INTO crm_users(id,username,display_name,role,status,created_at) "
        "VALUES('usr_alex','alexli','Alex Li','admin','active',?) ON CONFLICT(id) DO NOTHING",
        (stamp,),
    )
    conn.execute(
        """INSERT INTO customers(id,name,domain,country,tz,owner_user_id,source_primary,status,excluded,created_at,updated_at)
           VALUES('CUS-MAIL-1','Iberia Polymer SL','iberiapolymer.es','Spain','Europe/Madrid','usr_alex','Manual','待跟进',0,?,?)""",
        (stamp, stamp),
    )
    conn.execute(
        """INSERT INTO contacts(id,customer_id,name,role,role_class,email,whatsapp,verify_result,email_mx,verified_at,is_do_not_send)
           VALUES('CON-MAIL-1','CUS-MAIL-1','Elena Ruiz','Procurement Lead','采购','elena@iberiapolymer.es','+34600111222','通过',1,?,0)""",
        (stamp,),
    )
    conn.execute(
        """INSERT INTO customers(id,name,domain,country,tz,owner_user_id,source_primary,status,excluded,created_at,updated_at)
           VALUES('CUS-FUP-2','nordic polymer ab','nordicpolymer.se','Sweden','Europe/Stockholm','usr_alex','Manual','待跟进',0,?,?)""",
        (stamp, stamp),
    )
    conn.execute(
        """INSERT INTO contacts(id,customer_id,name,role,role_class,email,whatsapp,verify_result,email_mx,verified_at,is_do_not_send)
           VALUES('CON-FUP-2','CUS-FUP-2','Sven Holm','Procurement Manager','采购','sven@nordicpolymer.se','+46701112233','通过',1,?,0)""",
        (stamp,),
    )
    conn.execute(
        """INSERT INTO tasks(id,customer_id,action,kind,task_type,is_send,requires_approval,status,priority,due_date,trigger_type,trigger_at,note,assigned_user_id,created_at,updated_at)
           VALUES('TSK-MAIL-1','CUS-MAIL-1','跟进无回复','action','no_reply_followup',1,1,'open','P1','2026-12-01 09:00','no_reply_at','2026-12-01 09:00','【系统节奏任务 customer-cadence-v2】','usr_alex',?,?)""",
        (stamp, stamp),
    )
    conn.execute(
        """INSERT INTO tasks(id,customer_id,action,kind,task_type,is_send,requires_approval,status,priority,due_date,trigger_type,trigger_at,note,assigned_user_id,created_at,updated_at)
           VALUES('TSK-FUP-2','CUS-FUP-2','跟进无回复','action','no_reply_followup',1,1,'open','P1','2026-12-01 09:00','no_reply_at','2026-12-01 09:00','【系统节奏任务 customer-cadence-v2】','usr_alex',?,?)""",
        (stamp, stamp),
    )
    conn.execute(
        """INSERT INTO email_outbox(id,customer_id,contact_id,task_id,to_addr,subject,body_text,attachments_json,send_at_beijing,status,approval_status,content_hash,ai_metadata_json,sales_owner_user_id,created_at,updated_at)
           VALUES('EML-OLD-1','CUS-MAIL-1','CON-MAIL-1','TSK-MAIL-1','elena@iberiapolymer.es','Antioxidant inquiry','Hello Elena','[]','2026-12-01 16:00:00','awaiting_approval','awaiting_approval','hash_old',?,?,?,?)""",
        (
            json.dumps({"review_rewrite": {"source_email_id": "EML-ORIG-1"}}),
            "usr_alex",
            stamp,
            stamp,
        ),
    )
    conn.execute(
        """INSERT INTO email_inbound(id,message_id,imap_folder,imap_uidvalidity,imap_uid,from_name,from_addr,to_json,subject,body_text,received_at_bj,kind,match_status,customer_id,contact_id,created_at)
           VALUES('INB-1','<msg-in-1@iberiapolymer.es>','INBOX','100','10','Elena Ruiz','elena@iberiapolymer.es','["alex@lanjingchemical.com"]','Re: Antioxidant inquiry','Please send TDS for AO-1010',?,'reply','applied','CUS-MAIL-1','CON-MAIL-1',?)""",
        (stamp, stamp),
    )
    conn.execute(
        """INSERT INTO email_reply_analysis(id,inbound_id,customer_id,provider,model,prompt_version,input_hash,status,failure_count,next_retry_at,created_at,updated_at)
           VALUES('AIR-1','INB-1','CUS-MAIL-1','codex','fixture','v1','hash_in_1','failed',1,'2020-01-01 00:00:00',?,?)""",
        (stamp, stamp),
    )
    conn.execute(
        """INSERT INTO whatsapp_outbox(id,customer_id,contact_id,recipient_name,phone_e164,message,send_at_beijing,status,approval_status,content_hash,sales_owner_user_id,created_at,updated_at)
           VALUES('WAO-1','CUS-MAIL-1','CON-MAIL-1','Elena Ruiz','+34600111222','Hello Elena from China','2026-12-01 16:00:00','awaiting_approval','awaiting_approval','wa_hash_1','usr_alex',?,?)""",
        (stamp, stamp),
    )
    conn.execute(
        """INSERT INTO events(id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,subject,body,created_at)
           VALUES('EVT-1','CUS-MAIL-1','CON-MAIL-1','email','out','开发信',?,'Antioxidant inquiry','Hello Elena',?)""",
        ("2026-11-28 10:00:00", stamp),
    )


def _exercise_p3e(conn, *, env_patch=None, sqlite_path=None):
    from contextlib import ExitStack
    import company_runtime_scope as SCOPE
    import email_ai_sync as AISYNC
    import email_attachment_service as ATT
    import email_bounce_contact_recovery as BCR
    import email_bounce_service as BS
    import email_bounce_sync as BSYNC
    import email_engagement_history_projection as ENG_HIST
    import email_engagement_service as ENG
    import email_followup_sync as FUPSYNC
    import email_reply_sync as RSYNC
    import email_review_rewrite_service as RRS
    import email_signature_service as SIG
    import multi_sales_company_shared_read as SHARED_READ
    import multi_sales_email_policy as POLICY
    import multi_sales_identity as MSI
    import multi_sales_original_navigation_m635 as ORIG_NAV
    import multi_sales_suspended_jobs as MSJ
    import whatsapp_history_sync as WA_HIST

    with DB_ACCESS.begin_write(conn):
        _seed_p3e_fixture(conn)
        MSI.ensure_schema(conn)
        MSI._active_user(conn, "usr_alex")
        backfill_res = MSI.backfill_legacy_alex(conn)
        sig_settings = SIG.get_settings(conn)
        BSYNC._set_state(conn, last_uid=42, uidvalidity="100", synced=True)
        RSYNC._set_state(conn, last_uid=55, uidvalidity="100", synced=True)
        b_state = BSYNC._ensure_state(conn)
        r_state = RSYNC._ensure_state(conn)
        unparsed_ready = BS.unparsed_finalization_schema_ready(conn)
        eng_ready = (ENG.schema_ready(conn), ENG.switches_ready(conn), ENG.tracking_switches(conn, "CUS-MAIL-1"))
        hist_sql = ENG_HIST.sql_parts(conn)
        prior_rewritten = RRS._prior_replacement(conn, "EML-ORIG-1")
        att_rows = list(conn.execute("SELECT attachments FROM events WHERE COALESCE(attachments,'')<>''"))
        followup_due = FUPSYNC.due_candidates(conn, limit=10, owner_user_id="usr_alex")
        suspended_cap = MSJ.capture(conn, "usr_alex")
        wa_rows = conn.execute("SELECT id, status FROM whatsapp_outbox WHERE customer_id='CUS-MAIL-1'").fetchall()
        bcr_count = conn.execute("SELECT count(*) FROM email_bounce_contact_recovery").fetchone()[0]
        shared_dir = SHARED_READ.directory(conn, "usr_alex", limit=20)
        shared_col = SHARED_READ.collection(conn, "usr_alex", "customers", limit=20)
        orig_board = ORIG_NAV.board(conn, "usr_alex", excluded="0")
        sender_ctx = POLICY.ai_sender_context(conn, "CUS-MAIL-1")
        _ = ATT.list_customer_uploads if hasattr(ATT, "list_customer_uploads") else None
        _ = WA_HIST.parse_chat_timestamp("2026-12-01 09:00") if hasattr(WA_HIST, "parse_chat_timestamp") else None
        _ = BCR.RULE_VERSION

    with ExitStack() as stack:
        if env_patch:
            stack.enter_context(patch.dict(os.environ, env_patch))
        if sqlite_path is not None:
            stack.enter_context(patch.object(db, "DB_PATH", sqlite_path))
            stack.enter_context(patch.object(SCOPE, "selected_db", return_value=sqlite_path))
        SCOPE.assert_scoped_runtime()
        ai_status = AISYNC.status()
        transport_gate = SCOPE.outbound_transport_ready()

    return {
        "backfill_changed": backfill_res.get("changed"),
        "sig_company": sig_settings.get("company_id"),
        "bounce_uid": b_state.get("last_uid"),
        "reply_uid": r_state.get("last_uid"),
        "unparsed_ready": unparsed_ready,
        "eng_ready": (eng_ready[0], eng_ready[1], bool(eng_ready[2])),
        "hist_has_join": "email_engagement_manifests" in hist_sql[1],
        "prior_rewritten_id": prior_rewritten["id"] if prior_rewritten else None,
        "att_count": len(att_rows),
        "followup_due_ids": [x["task_id"] for x in followup_due],
        "suspended_cap": suspended_cap,
        "wa_ids": [(r[0], r[1]) for r in wa_rows],
        "bcr_count": bcr_count,
        "shared_dir_names": [x["name"] for x in shared_dir["items"]],
        "shared_col_names": [x["name"] for x in shared_col["items"]],
        "orig_board_names": [x["name"] for col in orig_board["columns"] for x in col["items"]],
        "sender_ctx_email": (sender_ctx or {}).get("sender_email"),
        "transport_ready": bool(transport_gate),
        "ai_pending_count": len(ai_status.get("pending") or []),
        "ai_retry_deferred": ai_status.get("retry_deferred"),
    }


@unittest.skipUnless(_psycopg_available() and _find_pg_bin() is not None, "PG 17 toolchain + psycopg required")
class DualEngineP3EParityTests(unittest.TestCase):
    def test_p3e_mail_4193_whatsapp_identity_parity(self):
        scripts_dir = str(Path(__file__).resolve().parent.parent / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import postgres_isolated_rehearsal as PG_CLUSTER
        from postgres_schema_installer import install_schema, provision_three_roles

        with tempfile.TemporaryDirectory(prefix="crm-p3e-sqlite-") as tmp:
            sqlite_path = os.path.join(tmp, "crm.sqlite")
            with patch.dict(os.environ, {"CRM_DB_ENGINE": "sqlite"}):
                s_conn = db.get_conn(sqlite_path)
                try:
                    db.init_db(s_conn)
                    import postgres_extra_ddl
                    postgres_extra_ddl.apply(s_conn)
                    sqlite_out = _exercise_p3e(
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
                    "CRM_PG_SCHEMA": "crm_p3e_test",
                },
            ):
                m_conn = open_pg_connection()
                try:
                    with DB_ACCESS.begin_write(m_conn):
                        install_schema(
                            m_conn,
                            schema="crm_p3e_test",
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
                "CRM_PG_SCHEMA": "crm_p3e_test",
            }
            with patch.dict(os.environ, pg_env):
                try:
                    p_conn = db.get_conn()
                    try:
                        db.init_db(p_conn)
                        pg_out = _exercise_p3e(p_conn, env_patch=pg_env)
                    finally:
                        p_conn.close()
                finally:
                    close_pg_pools()

        self.assertEqual(pg_out, sqlite_out)
        self.assertEqual(pg_out["prior_rewritten_id"], "EML-OLD-1")
        self.assertEqual(pg_out["followup_due_ids"], ["TSK-FUP-2"])
        self.assertEqual(pg_out["shared_dir_names"], ["Iberia Polymer SL", "nordic polymer ab"])
        self.assertEqual(pg_out["wa_ids"], [("WAO-1", "awaiting_approval")])
        self.assertEqual(pg_out["ai_pending_count"], 1)
