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

BACKUP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "backups")
PG_BACKUP_DIR = os.path.join(BACKUP_DIR, "pg_joint")
DEFAULT_KEEP = 14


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
    verify_cold: bool = True,
) -> dict:
    """Atomically back up PostgreSQL schema + content-addressed `.worker_archive` together.

    Produces a self-contained bundle directory containing:
    - `db.dump` (`pg_dump --format=custom --schema=<schema>`)
    - `worker_archive/` (copied via `orchestrator_cold_store.backup_archive`)
    - `manifest.json` (SHA-256 digest, schema, cold-archive counts & integrity status)
    """
    import orchestrator_cold_store as COLD

    pg_host = host or os.environ.get("CRM_PG_HOST", "127.0.0.1")
    pg_port = port or os.environ.get("CRM_PG_PORT", "5432")
    pg_db = database or os.environ.get("CRM_PG_DATABASE", "postgres")
    pg_user = user or os.environ.get("CRM_PG_USER", "crm_migrator")
    pg_pw = password if password is not None else os.environ.get("CRM_PG_PASSWORD")
    pg_schema = schema or getattr(conn, "schema", None) or os.environ.get("CRM_PG_SCHEMA", "lanjing_crm")

    cold_pre = COLD.verify_integrity(conn) if verify_cold else None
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
        return {"ok": True, "bundle_dir": str(final_dir), "manifest": manifest}
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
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
    verify_after: bool = True,
) -> dict:
    """Restore a joint PostgreSQL + `.worker_archive` bundle and verify 100% integrity."""
    import orchestrator_cold_store as COLD

    bundle = Path(bundle_dir)
    manifest_path = bundle / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing manifest.json in {bundle}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    dump_path = bundle / str(manifest["db_dump_file"])
    actual_sha = _sha256_file(dump_path)
    if actual_sha != manifest["db_dump_sha256"]:
        raise ValueError(f"db.dump SHA-256 mismatch: {actual_sha} != {manifest['db_dump_sha256']}")

    pg_host = host or os.environ.get("CRM_PG_HOST", "127.0.0.1")
    pg_port = port or os.environ.get("CRM_PG_PORT", "5432")
    pg_db = database or os.environ.get("CRM_PG_DATABASE", "postgres")
    pg_user = user or os.environ.get("CRM_PG_USER", "crm_migrator")
    pg_pw = password if password is not None else os.environ.get("CRM_PG_PASSWORD")

    pg_restore = _find_pg_tool("pg_restore", pg_bin)
    env, cli_args = _pg_cli_env_and_args(
        host=pg_host, port=pg_port, database=pg_db, user=pg_user, password=pg_pw
    )
    cmd = [
        pg_restore,
        *cli_args,
        "--no-owner",
        "--no-acl",
        "--exit-on-error",
        str(dump_path),
    ]
    res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=300)
    if res.returncode != 0:
        raise RuntimeError(f"pg_restore failed ({res.returncode}): {res.stderr.strip()[:400]}")

    restore_stats = COLD.restore_archive(bundle / str(manifest["cold_archive_dir"]), target_conn)
    verify_res = COLD.verify_integrity(target_conn) if verify_after else None
    if verify_res is not None and not verify_res.get("ok"):
        raise RuntimeError(
            f"Cold archive integrity failed after restore: failed_count={verify_res.get('failed_count')}"
        )
    return {
        "ok": True,
        "bundle_dir": str(bundle),
        "schema": manifest["schema"],
        "db_dump_sha256": actual_sha,
        "cold_restore_stats": restore_stats,
        "cold_verify_after_restore": (
            {k: v for k, v in verify_res.items() if k != "failures"}
            if verify_res is not None else None
        ),
    }


def list_backups():
    if not os.path.isdir(BACKUP_DIR):
        return []
    out = []
    for f in sorted(os.listdir(BACKUP_DIR)):
        if not f.endswith(".db"):
            continue
        p = os.path.join(BACKUP_DIR, f)
        st = os.stat(p)
        out.append({"name": f, "size_kb": round(st.st_size / 1024, 1),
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
