"""Instance-local, immutable, content-addressed diagnostic archive.

Only explicitly approved maintenance may create references. An ordinary
SQLite backup with cold references needs the matching archive or hydration.
No archive garbage collection is implemented: old backups may need objects.
"""
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import zlib

FORMAT = "orchestrator_cold_ref_v1"
MAX_BYTES = 32 * 1024 * 1024
NAMES = frozenset(("notification_cleanup", "recalculate_today"))
ARCHIVE_ALL_NAMES = frozenset((
    "notification_cleanup",
    "recalculate_today",
    "daily_acquisition",
    "general_task_worker",
    "resolve_stale_drafts",
    "inbound_sync",
    "intake_research",
    "gate_recovery",
))


def root_for(conn):
    try:
        import database_access as DB_ACCESS
        if DB_ACCESS.db_dialect(conn) == "postgresql":
            import db as _db
            return Path(str(Path(_db.DB_PATH).resolve()) + ".worker_archive")
    except Exception:
        pass
    path = next((r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"), "")
    if not path:
        raise ValueError("Cold archive requires a file database")
    return Path(str(Path(path).resolve()) + ".worker_archive")


def _directory(conn, *, create=False):
    root = root_for(conn)
    if create:
        root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
        raise ValueError("Archive directory must be private and not a symlink")
    return root


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def read(conn, name, reference):
    if (name not in ARCHIVE_ALL_NAMES or reference.get("_step_storage_format") != FORMAT
            or reference.get("step_name") != name):
        raise ValueError("Cold archive step mismatch")
    sha, size = reference.get("sha256"), reference.get("raw_bytes")
    if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{64}", sha):
        raise ValueError("Invalid cold archive digest")
    if type(size) is not int or not 0 < size <= MAX_BYTES:
        raise ValueError("Invalid cold archive size")
    try:
        path = _directory(conn) / (sha + ".json.gz")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            mode = os.fstat(handle.fileno()).st_mode
            if not stat.S_ISREG(mode) or mode & 0o077:
                raise ValueError("Cold archive object must be a private regular file")
            with gzip.GzipFile(fileobj=handle) as stream:
                body = stream.read(size + 1)
        if len(body) != size or _digest(body) != sha:
            raise ValueError("Cold archive checksum/length mismatch")
        raw = body.decode("utf-8")
        if not isinstance(json.loads(raw), dict):
            raise ValueError("Invalid cold archive JSON")
        return raw
    except (OSError, EOFError, UnicodeError, ValueError, zlib.error) as exc:
        raise ValueError("Cold archive missing or invalid") from exc


def put(conn, name, raw, *, allowed_names=NAMES, root_override=None, sync_dir=True):
    parsed = json.loads(raw)
    if name not in allowed_names or not isinstance(parsed, dict):
        raise ValueError("Not an eligible diagnostic snapshot")
    body = raw.encode("utf-8")
    if not 0 < len(body) <= MAX_BYTES:
        raise ValueError("Cold archive size out of range")
    ref = {"_step_storage_format": FORMAT, "step_name": name,
           "sha256": _digest(body), "raw_bytes": len(body)}
    if name == "daily_acquisition":
        for key in ("discovery_run_id", "inventory_fingerprint"):
            val = parsed.get(key)
            if isinstance(val, str) and val and len(val) <= 128:
                ref[key] = val
        dr = parsed.get("daily_run")
        if isinstance(dr, dict) and isinstance(dr.get("id"), str) and dr["id"]:
            ref["daily_run_id"] = dr["id"][:128]
        res = parsed.get("result")
        if isinstance(res, dict) and isinstance(res.get("run_id"), str) and res["run_id"]:
            ref["work_run_id"] = res["run_id"][:128]
    if root_override is not None:
        root = Path(root_override)
        root.mkdir(mode=0o700, exist_ok=True)
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
            raise ValueError("Archive directory must be private and not a symlink")
    else:
        root = _directory(conn, create=True)
    dest = root / (ref["sha256"] + ".json.gz")
    if not dest.exists():
        fd, tmp = tempfile.mkstemp(prefix=".pending-", dir=root)
        try:
            with os.fdopen(fd, "wb") as handle:
                with gzip.GzipFile(fileobj=handle, mode="wb", mtime=0) as stream:
                    stream.write(body)
                handle.flush()
                if sync_dir:
                    os.fsync(handle.fileno())
            try:
                os.link(tmp, dest, follow_symlinks=False)
            except FileExistsError:
                pass  # never replace an immutable object, verify existing object
            if root_override is None and read(conn, name, ref) != raw:
                raise ValueError("Cold archive roundtrip mismatch")
            if sync_dir:
                dirfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(dirfd)
                finally:
                    os.close(dirfd)
                # Persist the directory entry itself before any database reference.
                dirfd = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(dirfd)
                finally:
                    os.close(dirfd)
        finally:
            os.unlink(tmp)
    elif root_override is None and read(conn, name, ref) != raw:
        raise ValueError("Cold archive roundtrip mismatch")
    return json.dumps(ref, sort_keys=True, separators=(",", ":"))


def extract_cold_ref(name, raw, *, decode_step_fn=None):
    """Extract a cold-archive reference from either a direct COLD.FORMAT row or
    a trimmed/compressed step carrying `_cold_archive_ref`.
    """
    if not raw or name not in ARCHIVE_ALL_NAMES:
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    if parsed.get("_step_storage_format") == FORMAT:
        return parsed
    if parsed.get("_step_storage_format") == "orchestrator_snapshot_zlib_v1" and decode_step_fn is not None:
        try:
            unpacked = json.loads(decode_step_fn(name, raw))
        except Exception:
            return None
        parsed = unpacked if isinstance(unpacked, dict) else {}
    nested = parsed.get("_cold_archive_ref")
    if isinstance(nested, dict) and nested.get("_step_storage_format") == FORMAT:
        return nested
    return None


def verify_integrity(conn, *, limit: int | None = None) -> dict:
    """Verify every cold-archive reference stored in `worker_orchestrator_steps`.

    Checks file presence, private permissions, gzip decompression, byte length,
    and SHA-256 checksum for both top-level COLD.FORMAT rows and nested
    `_cold_archive_ref` references.
    """
    import orchestrator_log_codec as _codec

    sql = "SELECT id, step_name, result_json FROM worker_orchestrator_steps WHERE result_json IS NOT NULL ORDER BY id"
    if limit is not None and int(limit) > 0:
        sql += f" LIMIT {int(limit)}"
    checked = 0
    verified = 0
    missing_or_corrupt: list[dict] = []
    seen_shas: set[str] = set()
    for row in conn.execute(sql).fetchall():
        sid = row["id"] if isinstance(row, dict) or hasattr(row, "keys") else row[0]
        sname = row["step_name"] if isinstance(row, dict) or hasattr(row, "keys") else row[1]
        raw = row["result_json"] if isinstance(row, dict) or hasattr(row, "keys") else row[2]
        ref = extract_cold_ref(sname, raw, decode_step_fn=_codec.decode_step)
        if not ref:
            continue
        checked += 1
        sha = str(ref.get("sha256") or "")
        if sha and sha in seen_shas:
            verified += 1
            continue
        try:
            read(conn, sname, ref)
            verified += 1
            if sha:
                seen_shas.add(sha)
        except Exception as exc:
            missing_or_corrupt.append({
                "step_id": sid,
                "step_name": sname,
                "sha256": sha,
                "error": f"{type(exc).__name__}: {exc}",
            })
    return {
        "ok": len(missing_or_corrupt) == 0,
        "checked_refs": checked,
        "verified_refs": verified,
        "unique_objects_verified": len(seen_shas),
        "failed_count": len(missing_or_corrupt),
        "failures": missing_or_corrupt[:50],
    }


def backup_archive(conn, target_dir: str | Path) -> dict:
    """Copy and SHA-256-verify all immutable `.json.gz` cold archive objects to `target_dir`."""
    src = _directory(conn, create=False)
    dst = Path(target_dir).resolve()
    dst.mkdir(parents=True, mode=0o700, exist_ok=True)
    copied = 0
    skipped = 0
    for item in sorted(src.iterdir()):
        if not item.name.endswith(".json.gz") or not re.fullmatch(r"[0-9a-f]{64}\.json\.gz", item.name):
            continue
        expected_sha = item.name[:-8]
        with gzip.open(item, "rb") as handle:
            body = handle.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES or _digest(body) != expected_sha:
            raise ValueError(f"Source cold archive corrupt: {item.name}")
        out_path = dst / item.name
        if out_path.exists():
            skipped += 1
            continue
        fd, tmp = tempfile.mkstemp(prefix=".bak-", dir=dst)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(item.read_bytes())
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.link(tmp, out_path, follow_symlinks=False)
            copied += 1
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    return {"ok": True, "source": str(src), "target": str(dst), "copied": copied, "skipped_existing": skipped}


def restore_archive(source_dir: str | Path, conn) -> dict:
    """Restore verified `.json.gz` objects from `source_dir` into the active cold archive."""
    src = Path(source_dir).resolve()
    if not src.is_dir():
        raise ValueError(f"Backup archive directory missing: {src}")
    dst = _directory(conn, create=True)
    restored = 0
    skipped = 0
    for item in sorted(src.iterdir()):
        if not item.name.endswith(".json.gz") or not re.fullmatch(r"[0-9a-f]{64}\.json\.gz", item.name):
            continue
        expected_sha = item.name[:-8]
        with gzip.open(item, "rb") as handle:
            body = handle.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES or _digest(body) != expected_sha:
            raise ValueError(f"Backup cold archive object corrupt: {item.name}")
        out_path = dst / item.name
        if out_path.exists():
            skipped += 1
            continue
        fd, tmp = tempfile.mkstemp(prefix=".restore-", dir=dst)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(item.read_bytes())
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.link(tmp, out_path, follow_symlinks=False)
            restored += 1
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    return {"ok": True, "source": str(src), "target": str(dst), "restored": restored, "skipped_existing": skipped}
