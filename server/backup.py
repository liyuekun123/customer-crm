"""UP-19 · 数据库一致性备份 + 轮转。

用法
----
    ./.venv/bin/python server/backup.py                # 备份并保留最近 14 份
    ./.venv/bin/python server/backup.py --keep 30      # 保留 30 份
    ./.venv/bin/python server/backup.py --list         # 只列出已有备份

为什么不用 cp
-----------
SQLite 在写入过程中，数据文件可能处于「日志已写、主文件未落」的中间状态，
`cp` 抄到这种瞬间会得到一个损坏或缺失最新事务的副本。
`VACUUM INTO` 由 SQLite 自己产出一份完整一致的文件，且顺带整理碎片，
是官方推荐的备份方式。这也让定时任务不需要先把 Web 服务拉起来。
"""
import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import closing
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from db import DB_PATH, get_conn  # noqa: E402

logger = logging.getLogger(__name__)

BACKUP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "backups")
PG_BACKUP_DIR = os.path.join(BACKUP_DIR, "pg_joint")
BACKUP_STATUS_FILE = os.path.join(BACKUP_DIR, "backup_status.json")
BACKUP_ALERTS_FILE = os.path.join(BACKUP_DIR, "backup_alerts.jsonl")
DEFAULT_KEEP = 14


def _record_backup_outcome(
    *,
    ok: bool,
    engine: str,
    bundle: str | None = None,
    kept: int | None = None,
    backup_role: str | None = None,
    error: str | None = None,
) -> dict:
    """Persist structured backup status & append failure alerts (never raises)."""
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    status_path = Path(BACKUP_STATUS_FILE)
    prev: dict = {}
    try:
        status_path.parent.mkdir(parents=True, exist_ok=True)
        if status_path.is_file():
            prev = json.loads(status_path.read_text(encoding="utf-8"))
            if not isinstance(prev, dict):
                prev = {}
    except Exception:
        prev = {}

    if ok:
        state = {
            **prev,
            "ok": True,
            "engine": engine,
            "last_ok_at": now,
            "last_bundle": bundle,
            "kept": kept,
            "backup_role": backup_role,
            "consecutive_failures": 0,
            "last_error": None,
        }
    else:
        failures = int(prev.get("consecutive_failures") or 0) + 1
        err_short = str(error or "unknown_error")[:400]
        state = {
            **prev,
            "ok": False,
            "engine": engine,
            "last_error_at": now,
            "last_error": err_short,
            "backup_role": backup_role,
            "consecutive_failures": failures,
        }
        logger.error(
            "crm_backup_failed engine=%s role=%s consecutive_failures=%d err=%s",
            engine,
            backup_role or "",
            failures,
            err_short,
        )
        try:
            with open(BACKUP_ALERTS_FILE, "a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "at": now,
                            "event": "crm_backup_failed",
                            "engine": engine,
                            "backup_role": backup_role,
                            "consecutive_failures": failures,
                            "error": err_short,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                    + "\n"
                )
        except Exception:
            pass
    try:
        tmp = status_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, status_path)
    except Exception:
        pass
    return state


def _load_pg_config_with_env_file(
    *,
    env_file: str | None = None,
    schema: str | None = None,
) -> dict:
    """Resolve formal PostgreSQL configuration via `postgres_config.postgres_config()`.

    Supports `CRM_PG_DSN`, `CRM_PG_ENV_FILE`, `CRM_PG_BACKUP_ENV_FILE`, and `CRM_PG_*`
    through the single canonical loader (including 0600 file-mode enforcement).
    """
    import postgres_config as PG_CFG

    if not env_file:
        return PG_CFG.postgres_config(schema=schema, require=True)

    # Isolate backup env-file resolution so CRM_PG_BACKUP_ENV_FILE credentials
    # (e.g. crm_readonly) cleanly override runtime CRM_PG_USER/PASSWORD/DSN
    # while still passing through postgres_config's 0600 & test-isolation checks.
    override_keys = (
        "CRM_PG_ENV_FILE",
        "CRM_PG_DSN",
        "CRM_PG_HOST",
        "CRM_PG_PORT",
        "CRM_PG_DATABASE",
        "CRM_PG_DB",
        "CRM_PG_USER",
        "CRM_PG_PASSWORD",
        "CRM_PG_SCHEMA",
    )
    saved = {k: os.environ.get(k) for k in override_keys}
    try:
        for k in override_keys:
            os.environ.pop(k, None)
        os.environ["CRM_PG_ENV_FILE"] = str(env_file)
        return PG_CFG.postgres_config(schema=schema, require=True)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _resolve_pg_params(
    conn=None,
    *,
    host: str | None = None,
    port: int | str | None = None,
    database: str | None = None,
    user: str | None = None,
    password: str | None = None,
    schema: str | None = None,
    backup_env_file: str | None = None,
) -> dict:
    """Resolve PG CLI params exclusively via `postgres_config` + `psycopg.conninfo`.

    Verifies that resolved `(host, port, database, schema)` match the live `conn`
    when `conn` is provided—failing closed on any target mismatch.
    """
    from psycopg import conninfo as pg_conninfo
    import postgres_config as PG_CFG

    explicit_creds = any(x is not None for x in (host, port, database, user, password))
    chosen_env_file = backup_env_file if not explicit_creds else None
    cfg = _load_pg_config_with_env_file(env_file=chosen_env_file, schema=schema)
    parsed = pg_conninfo.conninfo_to_dict(cfg["conninfo"])

    resolved_host = str(host or parsed.get("host") or cfg.get("host") or "").strip()
    resolved_port = str(port or parsed.get("port") or cfg.get("port") or "5432").strip()
    resolved_db = str(database or parsed.get("dbname") or cfg.get("database") or "").strip()
    resolved_user = str(user or parsed.get("user") or cfg.get("user") or "").strip()
    resolved_pw = password if password is not None else parsed.get("password")
    resolved_schema = PG_CFG.validate_pg_ident(
        str(schema or getattr(conn, "schema", None) or cfg.get("schema") or "public"),
        "schema",
    )
    if not resolved_host or not resolved_db or not resolved_user:
        raise RuntimeError(
            "Incomplete PostgreSQL CLI parameters resolved from formal config "
            f"(host={resolved_host!r}, database={resolved_db!r}, user={resolved_user!r})"
        )

    # Cross-check resolved CLI target against the active PG connection to guarantee
    # pg_dump / pg_restore target the exact same server, database, and schema.
    if conn is not None:
        raw_pg = getattr(conn, "_pg_conn", conn)
        info = getattr(raw_pg, "info", None)
        if info is not None:
            conn_host = str(getattr(info, "host", "") or "").strip()
            conn_port = str(getattr(info, "port", "") or "").strip()
            conn_db = str(getattr(info, "dbname", "") or "").strip()
            if conn_host and resolved_host != conn_host:
                raise RuntimeError(
                    f"PG target host mismatch: CLI={resolved_host!r} != conn={conn_host!r}"
                )
            if conn_port and resolved_port != conn_port:
                raise RuntimeError(
                    f"PG target port mismatch: CLI={resolved_port!r} != conn={conn_port!r}"
                )
            if conn_db and resolved_db != conn_db:
                raise RuntimeError(
                    f"PG target database mismatch: CLI={resolved_db!r} != conn={conn_db!r}"
                )
        conn_schema = getattr(conn, "schema", None)
        if conn_schema and str(conn_schema) != resolved_schema:
            raise RuntimeError(
                f"PG target schema mismatch: CLI={resolved_schema!r} != conn={conn_schema!r}"
            )

    return {
        "host": resolved_host,
        "port": resolved_port,
        "database": resolved_db,
        "user": resolved_user,
        "password": resolved_pw,
        "schema": resolved_schema,
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _find_pg_tool(tool_name: str, pg_bin: str | Path | None = None) -> str:
    if pg_bin:
        cand = Path(pg_bin) / tool_name
        if cand.is_file():
            return str(cand)
    root = Path(__file__).resolve().parent.parent
    for rel in (
        "runtime/pg17_prod/pg17/install/bin",
        "runtime/pg_rehearsal/pg17/install/bin",
    ):
        cand = root / rel / tool_name
        if cand.is_file():
            return str(cand)
    found = shutil.which(tool_name)
    if found:
        return found
    raise FileNotFoundError(f"PostgreSQL tool not found: {tool_name}")


def _pg_cli_env_and_args(
    *,
    host: str,
    port: int | str,
    database: str,
    user: str,
    password: str | None = None,
) -> tuple[dict[str, str], list[str]]:
    env = dict(os.environ)
    if password:
        env["PGPASSWORD"] = password
    args = ["-h", str(host), "-p", str(port), "-U", str(user), "-d", str(database)]
    return env, args


def _bundle_size_bytes(bundle_dir: Path) -> int:
    total = 0
    for root_dir, _dirs, files in os.walk(bundle_dir):
        for fn in files:
            try:
                total += (Path(root_dir) / fn).stat().st_size
            except OSError:
                pass
    return total


def list_pg_joint_backups(dest_root: str | Path | None = None) -> list[dict]:
    root = Path(dest_root or PG_BACKUP_DIR)
    if not root.is_dir():
        return []
    out: list[dict] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not entry.is_dir() or not entry.name.startswith("pg_joint-"):
            continue
        manifest_file = entry / "manifest.json"
        if not manifest_file.is_file():
            continue
        st = entry.stat()
        manifest: dict = {}
        try:
            manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        except Exception:
            pass
        out.append({
            "name": entry.name,
            "engine": "postgresql",
            "schema": manifest.get("schema"),
            "size_kb": round(_bundle_size_bytes(entry) / 1024, 1),
            "mtime": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            "cold_objects": (manifest.get("cold_archive_stats") or {}).get("copied"),
            "bundle_dir": str(entry),
        })
    return out


def rotate_pg_joint_backups(dest_root: str | Path | None = None, keep: int = DEFAULT_KEEP) -> list[str]:
    if keep <= 0:
        return []
    root = Path(dest_root or PG_BACKUP_DIR)
    if not root.is_dir():
        return []
    bundles = sorted(
        (p for p in root.iterdir() if p.is_dir() and p.name.startswith("pg_joint-") and (p / "manifest.json").is_file()),
        key=lambda p: p.name,
    )
    removed: list[str] = []
    for old in bundles[:-keep]:
        try:
            shutil.rmtree(old)
            removed.append(old.name)
        except OSError:
            pass
    return removed


def make_pg_joint_backup(
    conn,
    *,
    dest_root: str | Path | None = None,
    host: str | None = None,
    port: int | str | None = None,
    database: str | None = None,
    user: str | None = None,
    password: str | None = None,
    schema: str | None = None,
    pg_bin: str | Path | None = None,
    backup_env_file: str | None = None,
    verify_cold: bool = True,
    keep: int = 0,
) -> dict:
    """Atomically back up PostgreSQL schema + content-addressed `.worker_archive` together.

    Uses formal `postgres_config` resolution (supporting `CRM_PG_DSN`, `CRM_PG_ENV_FILE`,
    and least-privilege `CRM_PG_BACKUP_ENV_FILE` such as `crm_readonly`) and verifies
    target server/database/schema match the active connection before dumping.
    """
    import orchestrator_cold_store as COLD

    eff_backup_env = (
        backup_env_file
        if backup_env_file is not None
        else (str(os.environ.get("CRM_PG_BACKUP_ENV_FILE") or "").strip() or None)
    )
    pg_user_label: str | None = user
    try:
        params = _resolve_pg_params(
            conn,
            host=host,
            port=port,
            database=database,
            user=user,
            password=password,
            schema=schema,
            backup_env_file=eff_backup_env,
        )
        pg_host = params["host"]
        pg_port = params["port"]
        pg_db = params["database"]
        pg_user = params["user"]
        pg_pw = params["password"]
        pg_schema = params["schema"]
        pg_user_label = pg_user

        cold_pre = COLD.verify_integrity(conn) if verify_cold else None
        # Release any implicit read-only PostgreSQL transaction opened by verify_integrity
        # BEFORE running potentially long pg_dump / cold-archive disk copies so PG's
        # idle_in_transaction_session_timeout (300s) can never terminate the connection.
        if conn is not None and getattr(conn, "in_transaction", False):
            conn.rollback()
        if cold_pre is not None and not cold_pre.get("ok"):
            raise RuntimeError(
                f"Cold archive integrity failed before backup: failed_count={cold_pre.get('failed_count')}"
            )

        out_root = Path(dest_root or PG_BACKUP_DIR)
        out_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        stage = Path(tempfile.mkdtemp(prefix=f".pg-joint-pending-{stamp}-", dir=str(out_root)))
        os.chmod(stage, 0o700)
        try:
            dump_path = stage / "db.dump"
            pg_dump = _find_pg_tool("pg_dump", pg_bin)
            env, cli_args = _pg_cli_env_and_args(
                host=pg_host, port=pg_port, database=pg_db, user=pg_user, password=pg_pw
            )
            cmd = [
                pg_dump,
                *cli_args,
                "--format=custom",
                f"--schema={pg_schema}",
                "--no-owner",
                "--no-acl",
                f"--file={dump_path}",
            ]
            res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=300)
            if res.returncode != 0:
                raise RuntimeError(f"pg_dump failed ({res.returncode}): {res.stderr.strip()[:400]}")

            archive_dir = stage / "worker_archive"
            archive_stats = COLD.backup_archive(conn, archive_dir)
            dump_sha = _sha256_file(dump_path)
            manifest = {
                "format": "pg_joint_cold_backup_v1",
                "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "schema": pg_schema,
                "database": pg_db,
                "backup_role": pg_user,
                "db_dump_file": "db.dump",
                "db_dump_bytes": dump_path.stat().st_size,
                "db_dump_sha256": dump_sha,
                "cold_archive_dir": "worker_archive",
                "cold_archive_stats": archive_stats,
                "cold_verify_before_backup": (
                    {k: v for k, v in cold_pre.items() if k != "failures"}
                    if cold_pre is not None else None
                ),
            }
            (stage / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True),
                encoding="utf-8",
            )
            final_dir = out_root / f"pg_joint-{pg_schema}-{stamp}"
            n = 1
            while final_dir.exists():
                n += 1
                final_dir = out_root / f"pg_joint-{pg_schema}-{stamp}-{n}"
            stage.rename(final_dir)
            removed = rotate_pg_joint_backups(out_root, keep=keep) if keep > 0 else []
            kept_now = len(list_pg_joint_backups(out_root))
            size_kb = round(_bundle_size_bytes(final_dir) / 1024, 1)
            _record_backup_outcome(
                ok=True,
                engine="postgresql",
                bundle=final_dir.name,
                kept=kept_now,
                backup_role=pg_user,
            )
            return {
                "ok": True,
                "engine": "postgresql",
                "backup_role": pg_user,
                "file": final_dir.name,
                "dir": str(out_root),
                "bundle_dir": str(final_dir),
                "size_kb": size_kb,
                "removed": removed,
                "kept": kept_now,
                "manifest": manifest,
            }
        except Exception:
            shutil.rmtree(stage, ignore_errors=True)
            raise
    except Exception as exc:
        _record_backup_outcome(
            ok=False,
            engine="postgresql",
            backup_role=pg_user_label,
            error=f"{type(exc).__name__}: {exc}",
        )
        raise


def restore_pg_joint_backup(
    bundle_dir: str | Path,
    target_conn,
    *,
    host: str | None = None,
    port: int | str | None = None,
    database: str | None = None,
    user: str | None = None,
    password: str | None = None,
    pg_bin: str | Path | None = None,
    owner_role: str | None = None,
    app_role: str | None = None,
    readonly_role: str | None = None,
    allow_non_empty: bool = False,
    verify_after: bool = True,
) -> dict:
    """Safely restore a joint PostgreSQL + `.worker_archive` bundle into an isolated target.

    Safety boundaries (P1-03):
    1. Refuses to overwrite a non-empty target schema unless `allow_non_empty=True` is explicit.
    2. Verifies `db.dump` SHA-256 against `manifest.json` before touching PostgreSQL.
    3. Restores PostgreSQL inside `--single-transaction --exit-on-error` (all-or-nothing).
    4. Restores `.worker_archive` and verifies 100% object integrity via `COLD.verify_integrity`;
       fails closed if any archive object is missing or corrupt.
    5. Explicitly rebuilds least-privilege grants for `app_role` (DML + sequence usage, no DDL)
       and optional `readonly_role` (SELECT only) after `--no-acl` restore.
    """
    import orchestrator_cold_store as COLD
    import postgres_config as PG_CFG
    from psycopg import sql

    bundle = Path(bundle_dir)
    manifest_path = bundle / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing manifest.json in {bundle}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    target_schema = PG_CFG.validate_pg_ident(str(manifest["schema"]), "schema")
    dump_path = bundle / str(manifest["db_dump_file"])
    if not dump_path.is_file():
        raise FileNotFoundError(f"Missing db.dump in {bundle}")
    actual_sha = _sha256_file(dump_path)
    if actual_sha != manifest["db_dump_sha256"]:
        raise ValueError(f"db.dump SHA-256 mismatch: {actual_sha} != {manifest['db_dump_sha256']}")

    archive_src = bundle / str(manifest["cold_archive_dir"])
    if not archive_src.is_dir():
        raise FileNotFoundError(f"Missing cold archive directory in {bundle}: {archive_src}")

    # 1. Fail-closed target isolation guard: refuse non-empty target schema by default
    raw_pg = getattr(target_conn, "_pg_conn", target_conn)
    existing_tables = raw_pg.execute(
        """SELECT COUNT(*) FROM information_schema.tables
           WHERE table_schema = %s AND table_type = 'BASE TABLE'""",
        (target_schema,),
    ).fetchone()[0]
    raw_pg.rollback()
    if int(existing_tables or 0) > 0 and not allow_non_empty:
        raise RuntimeError(
            f"Refusing to restore into non-empty target schema {target_schema!r} "
            f"({existing_tables} existing tables); use an isolated empty target"
        )

    params = _resolve_pg_params(
        target_conn, host=host, port=port, database=database, user=user, password=password, schema=target_schema
    )
    pg_restore = _find_pg_tool("pg_restore", pg_bin)
    env, cli_args = _pg_cli_env_and_args(
        host=params["host"],
        port=params["port"],
        database=params["database"],
        user=params["user"],
        password=params["password"],
    )
    # 2. Single-transaction atomic pg_restore (rolls back completely on any SQL error)
    cmd = [
        pg_restore,
        *cli_args,
        "--single-transaction",
        "--no-owner",
        "--no-acl",
        "--exit-on-error",
        str(dump_path),
    ]
    res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=300)
    if res.returncode != 0:
        raise RuntimeError(f"pg_restore failed ({res.returncode}): {res.stderr.strip()[:400]}")

    # 3. Rebuild official converged 3-role least-privilege grants by reusing
    #    postgres_schema_installer.grant_converged_roles() directly (single source
    #    of truth—never duplicate table/sequence grant rules here).
    grants_applied: list[str] = []
    if owner_role or app_role or readonly_role:
        import postgres_schema_installer as PG_SCHEMA

        eff_owner = PG_CFG.validate_pg_ident(owner_role or "crm_migrator", "owner_role")
        eff_app = PG_CFG.validate_pg_ident(app_role or "crm_app", "app_role")
        eff_readonly = PG_CFG.validate_pg_ident(readonly_role or "crm_readonly", "readonly_role")
        schema_id = sql.Identifier(target_schema)
        raw_pg.execute(
            sql.SQL("ALTER SCHEMA {} OWNER TO {}").format(schema_id, sql.Identifier(eff_owner))
        )
        # Clear any stray grants before reapplying canonical converged 3-role rules
        raw_pg.execute(
            sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA {} FROM PUBLIC, {}, {}").format(
                schema_id, sql.Identifier(eff_app), sql.Identifier(eff_readonly)
            )
        )
        raw_pg.execute(
            sql.SQL("REVOKE ALL ON ALL SEQUENCES IN SCHEMA {} FROM PUBLIC, {}, {}").format(
                schema_id, sql.Identifier(eff_app), sql.Identifier(eff_readonly)
            )
        )
        PG_SCHEMA.grant_converged_roles(
            raw_pg,
            target_schema,
            migrator=eff_owner,
            app=eff_app,
            readonly=eff_readonly,
        )
        raw_pg.commit()
        grants_applied = [f"owner:{eff_owner}", f"app:{eff_app}", f"readonly:{eff_readonly}"]

    # 4. Fail-closed cold archive restore + 100% integrity verification
    restore_stats = COLD.restore_archive(archive_src, target_conn)
    verify_res = COLD.verify_integrity(target_conn) if verify_after else None
    if verify_res is not None and not verify_res.get("ok"):
        raise RuntimeError(
            f"Cold archive integrity failed after restore: failed_count={verify_res.get('failed_count')}"
        )
    return {
        "ok": True,
        "bundle_dir": str(bundle),
        "schema": target_schema,
        "db_dump_sha256": actual_sha,
        "grants_applied": grants_applied,
        "cold_restore_stats": restore_stats,
        "cold_verify_after_restore": (
            {k: v for k, v in verify_res.items() if k != "failures"}
            if verify_res is not None else None
        ),
    }


def _active_engine() -> str:
    try:
        from database_engine_config import selected_engine
        return selected_engine()
    except Exception:
        return os.environ.get("CRM_DB_ENGINE", "sqlite").strip().lower() or "sqlite"


def list_backups():
    if _active_engine() == "postgresql":
        return list_pg_joint_backups(PG_BACKUP_DIR)
    if not os.path.isdir(BACKUP_DIR):
        return []
    out = []
    for f in sorted(os.listdir(BACKUP_DIR)):
        if not f.endswith(".db"):
            continue
        p = os.path.join(BACKUP_DIR, f)
        st = os.stat(p)
        out.append({"name": f, "engine": "sqlite", "size_kb": round(st.st_size / 1024, 1),
                    "mtime": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")})
    return out


def _unique_dest(base_dir: str, stamp: str) -> tuple[str, str]:
    """VACUUM INTO 拒绝覆盖已存在的文件，所以同秒重复备份要换名。

    踩过的坑：文件名只到秒，连续调两次就 `output file already exists`。
    """
    name = f"luoke_crm-{stamp}.db"
    n = 1
    while os.path.exists(os.path.join(base_dir, name)):
        n += 1
        name = f"luoke_crm-{stamp}-{n}.db"
    return name, os.path.join(base_dir, name)


def make_backup(keep: int = DEFAULT_KEEP) -> dict:
    """Unified backup entrypoint for CRM Web UI, API, and scheduled CLI/cron.

    Automatically dispatches by active engine:
    - PostgreSQL: atomic `pg_dump` + `.worker_archive` joint bundle with rotation.
    - SQLite: `VACUUM INTO` + cold-archive hydration + `PRAGMA quick_check` + rotation.
    """
    if _active_engine() == "postgresql":
        with closing(get_conn()) as conn:
            return make_pg_joint_backup(conn, dest_root=PG_BACKUP_DIR, keep=keep)
    if not os.path.isfile(DB_PATH):
        raise SystemExit(f"数据库不存在：{DB_PATH}")
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    # Never expose a half-written or archive-dependent backup to rotation.
    # The temporary file has private permissions and no .db suffix.
    fd, pending = tempfile.mkstemp(prefix=".backup-pending-", dir=BACKUP_DIR)
    os.close(fd)
    try:
        with closing(get_conn()) as conn:
            conn.execute("VACUUM INTO ?", (pending,))
            from orchestrator_log_lifecycle import hydrate_backup
            with closing(sqlite3.connect(pending)) as snapshot:
                hydrate_backup(conn, snapshot)
                if snapshot.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise RuntimeError("Backup quick_check failed")
        with open(pending, "rb") as handle:
            os.fsync(handle.fileno())
        for _ in range(100):
            name, dest = _unique_dest(BACKUP_DIR, stamp)
            try:
                os.link(pending, dest)
                break
            except FileExistsError:
                continue
        else:
            raise RuntimeError("Could not reserve a unique backup name")
        dirfd = os.open(BACKUP_DIR, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    finally:
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                os.unlink(pending + suffix)
            except FileNotFoundError:
                pass

    files = sorted(f for f in os.listdir(BACKUP_DIR) if f.endswith(".db"))
    removed = []
    if keep > 0:
        for old in files[:-keep]:
            try:
                os.remove(os.path.join(BACKUP_DIR, old))
                removed.append(old)
            except OSError:
                pass
    return {"file": name, "dir": BACKUP_DIR,
            "size_kb": round(os.path.getsize(dest) / 1024, 1),
            "removed": removed, "kept": len(list_backups())}


def main():
    if "--pg-backup" in sys.argv:
        dest = None
        if "--dest" in sys.argv:
            dest = sys.argv[sys.argv.index("--dest") + 1]
        with closing(get_conn()) as conn:
            res = make_pg_joint_backup(conn, dest_root=dest)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    if "--pg-restore" in sys.argv:
        bundle = sys.argv[sys.argv.index("--pg-restore") + 1]
        with closing(get_conn()) as conn:
            res = restore_pg_joint_backup(bundle, conn)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    if "--list" in sys.argv:
        items = list_backups()
        print(f"备份目录：{BACKUP_DIR}")
        print(f"共 {len(items)} 份")
        for x in items:
            print(f"  {x['mtime']}  {x['size_kb']:>9} KB  {x['name']}")
        return
    keep = DEFAULT_KEEP
    if "--keep" in sys.argv:
        keep = int(sys.argv[sys.argv.index("--keep") + 1])
    r = make_backup(keep)
    print(f"已备份：{r['file']}（{r['size_kb']} KB）")
    print(f"目录：{r['dir']}")
    if r["removed"]:
        print(f"轮转删除 {len(r['removed'])} 份：{', '.join(r['removed'])}")
    print(f"当前保留 {r['kept']} 份")


if __name__ == "__main__":
    main()
