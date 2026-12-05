"""SQLite 连接与初始化 (P0)。

- DB_PATH 可用环境变量 CRM_DB 覆盖。
- 提供 IdGen 生成 CUS-0001 / CON-0001 / EVT-0001 / TSK-0001 形式的稳定主键。
"""
import os
import sqlite3
import sqlite_connection_policy as SQLITE
import database_access as DB_ACCESS
import datetime
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
SCHEMA_PATH = os.path.join(BASE, "schema.sql")
PRODUCTION_DB_PATH = os.path.realpath(os.path.join(BASE, "data", "luoke_crm.db"))
LANJING_PRODUCTION_DB_PATH = os.path.realpath(os.path.join(BASE, "data", "lanjing_crm.db"))
DB_PATH = os.environ.get("CRM_DB", PRODUCTION_DB_PATH)
# Background discovery and the HTTP API share one WAL database. SQLite's
# default five-second writer wait is too short for occasional concurrent
# transactions; keep the wait bounded so genuine deadlocks still surface.
SQLITE_BUSY_TIMEOUT_SECONDS = SQLITE.CRM_TIMEOUT


def _running_test_process() -> bool:
    if str(os.environ.get("CRM_TEST_MODE") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return True
    argv = " ".join(str(x) for x in sys.argv).lower()
    if "unittest" in argv or "pytest" in argv:
        return True
    return any(os.path.basename(str(x)).lower().startswith("test_") for x in sys.argv)


def _assert_safe_db_path(path: str) -> None:
    if not _running_test_process():
        return
    if os.path.realpath(path) in {PRODUCTION_DB_PATH, LANJING_PRODUCTION_DB_PATH}:
        raise RuntimeError(
            "测试进程禁止连接真实 CRM 数据库 server/data/luoke_crm.db 或 server/data/lanjing_crm.db；"
            "请先设置 CRM_DB 为临时数据库或在测试 setUp 中覆盖 db.DB_PATH。"
        )


def now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_conn(db_path: str | None = None):
    from database_engine_config import selected_engine
    engine = selected_engine()
    if engine == "postgresql":
        if db_path is not None:
            raise RuntimeError("Explicit SQLite path cannot be passed when CRM_DB_ENGINE=postgresql")
        from database_runtime_factory import open_pg_connection
        conn = open_pg_connection()
        if not _running_test_process():
            import luoke_business_context as _brand
            if _brand.PUBLIC_BRAND == "lanjing":
                try:
                    _sig = conn.execute(
                        "SELECT signature_text,signature_html FROM email_signature_settings "
                        "WHERE company_id='LANJING'"
                    ).fetchone()
                    if conn.in_transaction:
                        conn.rollback()
                except DB_ACCESS.DBError as exc:
                    if conn.in_transaction:
                        conn.rollback()
                    if "does not exist" not in str(exc).lower() and "no such table" not in str(exc).lower():
                        conn.close()
                        raise
                else:
                    if _sig:
                        _brand.EMAIL_SIGNATURE_TEXT = _sig["signature_text"]
                        _brand.EMAIL_SIGNATURE_HTML = _sig["signature_html"]
        return conn
    from database_engine_config import require_legacy_sqlite
    require_legacy_sqlite()
    path = db_path or DB_PATH
    _assert_safe_db_path(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    from legacy_archive_guard import is_frozen
    conn = SQLITE.open_connection(
        path, mode="ro" if is_frozen(path) else "create",
        timeout=SQLITE_BUSY_TIMEOUT_SECONDS, rows=True, foreign_keys=True,
    )
    # API and background workers are distinct processes. Refresh the active
    # signature at each production connection boundary, without schema writes
    # or touching the archived Luoke database.
    if (os.path.realpath(path) == LANJING_PRODUCTION_DB_PATH
            and not _running_test_process()):
        import luoke_business_context as _brand
        if _brand.PUBLIC_BRAND == "lanjing":
            try:
                _sig = conn.execute(
                    "SELECT signature_text,signature_html FROM email_signature_settings "
                    "WHERE company_id='LANJING'"
                ).fetchone()
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc).lower():
                    conn.close()
                    raise
            else:
                if _sig:
                    _brand.EMAIL_SIGNATURE_TEXT = _sig["signature_text"]
                    _brand.EMAIL_SIGNATURE_HTML = _sig["signature_html"]
    return conn


def init_db(conn: sqlite3.Connection | None = None, *, _force_sqlite_reference: bool = False) -> None:
    from database_engine_config import selected_engine
    engine = "sqlite" if _force_sqlite_reference else selected_engine()
    if engine == "postgresql":
        if conn is not None and DB_ACCESS.db_dialect(conn) != "postgresql":
            raise RuntimeError(
                "SQLite connection is not yet enabled when CRM_DB_ENGINE=postgresql"
            )
        own = conn is None
        if own:
            conn = get_conn()
        try:
            schema = getattr(conn, "schema", "public") or "public"
            from postgres_schema_installer import verify_installed_schema
            counts = verify_installed_schema(conn, schema=schema)
            if counts["ordinary_tables"] == 0:
                if os.environ.get("CRM_PG_AUTO_INSTALL_SCHEMA") == "1":
                    from postgres_schema_installer import install_schema
                    with DB_ACCESS.begin_write(conn):
                        install_schema(conn, schema=schema)
                else:
                    raise RuntimeError(
                        f"PostgreSQL schema {schema!r} is not initialized"
                    )
            import multi_sales_identity as MULTI_SALES
            from prospect_discovery_seed import seed_mvp_products, sync_catalog_products
            from prospect_discovery_settings import seed_defaults
            with DB_ACCESS.begin_write(conn):
                MULTI_SALES.seed_bootstrap(conn)
                seed_mvp_products(conn, now_str())
                sync_catalog_products(conn, now_str())
                seed_defaults(conn, now_str())
            return
        finally:
            if own:
                conn.close()
    if not _force_sqlite_reference:
        from database_engine_config import require_legacy_sqlite
        require_legacy_sqlite()
    own = conn is None
    if own:
        conn = get_conn()
    # New optional attribution for *future* prospect Provider requests.
    # Historical calls must not be guessed/backfilled by timing coincidence.
    provider_cols={r[1] for r in conn.execute("PRAGMA table_info(provider_call_audit)")}
    if provider_cols and "prospect_candidate_id" not in provider_cols:
        conn.execute(
            "ALTER TABLE provider_call_audit ADD COLUMN prospect_candidate_id TEXT"
        )
        conn.commit()
    # Existing whatsapp_reply_assist tables from an earlier dev revision must be
    # upgraded before schema.sql creates indexes that reference the new column.
    wa_cols = {r[1] for r in conn.execute("PRAGMA table_info(whatsapp_reply_assist)")}
    if wa_cols and "reply_outbox_id" not in wa_cols:
        conn.execute("ALTER TABLE whatsapp_reply_assist ADD COLUMN reply_outbox_id TEXT REFERENCES whatsapp_outbox(id) ON DELETE SET NULL")
        conn.commit()
    # WeChat is an independent contact-channel identifier, never WhatsApp.
    # Existing production contacts gain the column without touching notes,
    # sender validation, approval or other contact identities.
    contact_cols={r[1] for r in conn.execute("PRAGMA table_info(contacts)")}
    if contact_cols and "wechat" not in contact_cols:
        conn.execute("ALTER TABLE contacts ADD COLUMN wechat TEXT")
        conn.commit()
    customer_cols = {r[1] for r in conn.execute("PRAGMA table_info(customers)")}
    if customer_cols:
        customer_additions = (
            ("owner", "TEXT"),
            ("lifecycle_state", "TEXT"),
            ("lifecycle_source", "TEXT"),
            ("lifecycle_updated_at", "TEXT"),
            ("account_tier", "TEXT"),
            ("relationship_state", "TEXT"),
            ("relationship_reason", "TEXT"),
            ("relationship_updated_at", "TEXT"),
            ("stop_reason", "TEXT"),
            ("stop_note", "TEXT"),
        )
        customer_changed = False
        for name, ddl in customer_additions:
            if name in customer_cols:
                continue
            conn.execute(f"ALTER TABLE customers ADD COLUMN {name} {ddl}")
            customer_changed = True
        if customer_changed:
            conn.commit()
    reply_analysis_cols = {
        r[1] for r in conn.execute("PRAGMA table_info(email_reply_analysis)")
    }
    if reply_analysis_cols:
        reply_analysis_changed = False
        for name, ddl in (
            ("failure_count", "INTEGER NOT NULL DEFAULT 0"),
            ("next_retry_at", "TEXT"),
        ):
            if name in reply_analysis_cols:
                continue
            conn.execute(f"ALTER TABLE email_reply_analysis ADD COLUMN {name} {ddl}")
            reply_analysis_changed = True
        if reply_analysis_changed:
            conn.commit()

    change_log_cols = {
        r[1] for r in conn.execute("PRAGMA table_info(change_log)")
    }
    for _pay_tbl in ("quotes", "sales_opportunities"):
        _pay_cols = {r[1] for r in conn.execute(f"PRAGMA table_info({_pay_tbl})")}
        if _pay_cols:
            _pay_changed = False
            for _col, _ddl in (
                ("actual_payment_terms", "TEXT"),
                ("payment_on_time", "INTEGER"),
                ("payment_note", "TEXT"),
            ):
                if _col not in _pay_cols:
                    conn.execute(f"ALTER TABLE {_pay_tbl} ADD COLUMN {_col} {_ddl}")
                    _pay_changed = True
            if _pay_changed:
                conn.commit()
    if change_log_cols:
        change_log_changed = False
        for name in ("worker_run_id", "evidence_json"):
            if name in change_log_cols:
                continue
            conn.execute(f"ALTER TABLE change_log ADD COLUMN {name} TEXT")
            change_log_changed = True
        if change_log_changed:
            conn.commit()
    discovery_run_cols = {
        r[1] for r in conn.execute("PRAGMA table_info(discovery_runs)")
    }
    if discovery_run_cols:
        discovery_run_changed = False
        for name, ddl in (
            ("created_by", "TEXT NOT NULL DEFAULT 'legacy_unknown'"),
            ("acquisition_run_id", "TEXT"),
        ):
            if name in discovery_run_cols:
                continue
            conn.execute(f"ALTER TABLE discovery_runs ADD COLUMN {name} {ddl}")
            discovery_run_changed = True
        if discovery_run_changed:
            conn.commit()
    agent_work_run_cols = {
        r[1] for r in conn.execute("PRAGMA table_info(agent_work_runs)")
    }
    if agent_work_run_cols:
        agent_work_run_changed = False
        for name, ddl in (
            ("actor", "TEXT NOT NULL DEFAULT 'legacy_unknown'"),
            ("acquisition_run_id", "TEXT"),
        ):
            if name in agent_work_run_cols:
                continue
            conn.execute(f"ALTER TABLE agent_work_runs ADD COLUMN {name} {ddl}")
            agent_work_run_changed = True
        if agent_work_run_changed:
            conn.commit()
    # P4 Gate schema evolves incrementally. Existing databases must gain
    # the columns before schema.sql creates indexes that reference them.
    gate_cols = {r[1] for r in conn.execute("PRAGMA table_info(task_gates)")}
    if gate_cols:
        gate_additions = (
            ("schedule_version", "TEXT NOT NULL DEFAULT 'gate-recovery-v1'"),
            ("next_check_at", "TEXT"),
            ("last_recovery_at", "TEXT"),
            ("last_result", "TEXT"),
            ("exhausted_at", "TEXT"),
            ("last_research_at", "TEXT"),
            ("next_retry_at", "TEXT"),
            ("finalized_at", "TEXT"),
            ("final_disposition", "TEXT"),
            ("paused_from_status", "TEXT"),
        )
        changed = False
        for name, ddl in gate_additions:
            if name in gate_cols:
                continue
            conn.execute(f"ALTER TABLE task_gates ADD COLUMN {name} {ddl}")
            changed = True
        if changed:
            conn.commit()
    with open(SCHEMA_PATH, encoding="utf-8") as f:
        conn.executescript(f.read())
    # M1 additive sales identity only; explicit legacy backfill is a separate, audited step.
    import multi_sales_identity as MULTI_SALES
    MULTI_SALES.ensure_schema(conn)
    # Independent external-agent credentials and human/agent intake audit.
    import customer_intake as CUSTOMER_INTAKE
    CUSTOMER_INTAKE.ensure_schema(conn)
    import email_draft_review_archive as REVIEW_ARCHIVE
    REVIEW_ARCHIVE.ensure_schema(conn)
    # Review holds survive refresh/restart on both fresh and existing databases.
    outbox_cols = {r[1] for r in conn.execute("PRAGMA table_info(email_outbox)")}
    if outbox_cols and "review_held_at" not in outbox_cols:
        conn.execute("ALTER TABLE email_outbox ADD COLUMN review_held_at TEXT")
        conn.commit()
    supply_daily_cols = {
        r[1] for r in conn.execute("PRAGMA table_info(acquisition_supply_daily)")
    }
    if supply_daily_cols:
        supply_daily_changed = False
        if "timezone" not in supply_daily_cols:
            conn.execute(
                "ALTER TABLE acquisition_supply_daily "
                "ADD COLUMN timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai'"
            )
            supply_daily_changed = True
        if "created_at" not in supply_daily_cols:
            conn.execute(
                "ALTER TABLE acquisition_supply_daily ADD COLUMN created_at TEXT"
            )
            supply_daily_changed = True
        if supply_daily_changed:
            conn.execute(
                """UPDATE acquisition_supply_daily
                   SET timezone=COALESCE(NULLIF(timezone,''),'Asia/Shanghai'),
                       created_at=COALESCE(created_at,updated_at,?)""",
                (now_str(),),
            )
            conn.commit()
    # Provenance backfill is based only on persisted Orchestrator step evidence.
    # It intentionally does not guess how legacy/manual Discovery Runs were started.
    missing_disc = {
        str(r[0]) for r in conn.execute(
            """SELECT id FROM discovery_runs
               WHERE created_by IS NULL
                  OR created_by NOT IN ('daily_acquisition','manual_api')
                  OR (created_by='daily_acquisition' AND acquisition_run_id IS NULL)"""
        )
    }
    missing_work = {
        str(r[0]) for r in conn.execute(
            """SELECT id FROM agent_work_runs
               WHERE actor IS NULL OR actor<>'daily_acquisition' OR acquisition_run_id IS NULL"""
        )
    }
    if missing_disc or missing_work:
        import json as _json
        disc_map: dict[str, str | None] = {}
        work_map: dict[str, str | None] = {}
        for row in conn.execute(
            DB_ACCESS.sql_for(
                conn,
                sqlite="""SELECT result_json FROM worker_orchestrator_steps
                   WHERE step_name='daily_acquisition'
                     AND (instr(result_json,'discovery_run_id')>0 OR instr(result_json,'run_id')>0)
                   ORDER BY id DESC""",
                pg="""SELECT result_json FROM worker_orchestrator_steps
                   WHERE step_name='daily_acquisition'
                     AND (pg_catalog.strpos(COALESCE(result_json,''),'discovery_run_id')>0
                          OR pg_catalog.strpos(COALESCE(result_json,''),'run_id')>0)
                   ORDER BY id DESC""",
            )
        ):
            try:
                import orchestrator_log_codec as _LOG_CODEC
                decoded_raw = _LOG_CODEC.decode_step("daily_acquisition", row[0] or "{}", conn=conn)
                payload = _json.loads(decoded_raw or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            daily_id = (payload.get("daily_run") or {}).get("id") if isinstance(payload.get("daily_run"), dict) else None
            disc_id = payload.get("discovery_run_id")
            if disc_id and str(disc_id) in missing_disc and str(disc_id) not in disc_map:
                disc_map[str(disc_id)] = daily_id
            res = payload.get("result")
            work_id = res.get("run_id") if isinstance(res, dict) else None
            if work_id and str(work_id) in missing_work and str(work_id) not in work_map:
                work_map[str(work_id)] = daily_id
        if disc_map:
            conn.executemany(
                """UPDATE discovery_runs
                      SET created_by='daily_acquisition',
                          acquisition_run_id=COALESCE(acquisition_run_id,?)
                    WHERE id=?""",
                [(daily_id, disc_id) for disc_id, daily_id in disc_map.items()],
            )
        if work_map:
            conn.executemany(
                """UPDATE agent_work_runs
                      SET actor='daily_acquisition',
                          acquisition_run_id=COALESCE(acquisition_run_id,?)
                    WHERE id=?""",
                [(daily_id, work_id) for work_id, daily_id in work_map.items()],
            )
    # Prospect Discovery MVP seed is additive only: existing product configuration
    # is never overwritten by startup.
    from prospect_discovery_seed import seed_mvp_products, sync_catalog_products
    seed_mvp_products(conn, now_str())
    sync_catalog_products(conn, now_str())
    from prospect_discovery_settings import seed_defaults
    seed_defaults(conn, now_str())
    cols = {r[1] for r in conn.execute("PRAGMA table_info(email_inbound)")}
    if "body_html" not in cols:
        conn.execute("ALTER TABLE email_inbound ADD COLUMN body_html TEXT")
    conn.commit()
    if own:
        conn.close()


class IdGen:
    """按表内现有最大序号递增，生成零填充主键。

    ⚠️ 曾经踩过的坑：连续 `IdGen(conn, ...).next()` 两次、中间不落库，
    两次都从同一个 max 起算 → 撞主键。现在 next() 会直接查库，
    已被占用的号自动跳过。
    """

    def __init__(self, conn: sqlite3.Connection, table: str, prefix: str, width: int = 4):
        self.conn = conn
        self.table = table
        self.prefix = prefix
        self.width = width
        self._used: set[str] = set()
        self._dialect = DB_ACCESS.db_dialect(conn)
        self.n = 0
        if self._dialect == "sqlite":
            row = DB_ACCESS.last_display_id(conn, table, prefix)
            if row:
                try:
                    self.n = int(str(row[0]).split("-")[-1])
                except (ValueError, IndexError):
                    self.n = 0

    def next(self) -> str:
        if self._dialect == "postgresql":
            from postgres_display_ids import allocate_id

            while True:
                cand = allocate_id(self.conn, self.table, self.prefix, width=self.width)
                if cand in self._used:
                    continue
                if DB_ACCESS.display_id_exists(self.conn, self.table, cand):
                    continue
                self._used.add(cand)
                return cand
        while True:
            self.n += 1
            cand = f"{self.prefix}-{self.n:0{self.width}d}"
            if cand in self._used:
                continue
            if DB_ACCESS.display_id_exists(self.conn, self.table, cand):
                continue
            self._used.add(cand)
            return cand


if __name__ == "__main__":
    c = get_conn()
    init_db(c)
    print("initialized:", DB_PATH)
    print("tables:", [r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")])
