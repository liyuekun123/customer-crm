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


def root_for(conn):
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
    if (name not in NAMES or reference.get("_step_storage_format") != FORMAT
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


def put(conn, name, raw):
    if name not in NAMES or not isinstance(json.loads(raw), dict):
        raise ValueError("Not an eligible diagnostic snapshot")
    body = raw.encode("utf-8")
    if not 0 < len(body) <= MAX_BYTES:
        raise ValueError("Cold archive size out of range")
    ref = {"_step_storage_format": FORMAT, "step_name": name,
           "sha256": _digest(body), "raw_bytes": len(body)}
    root = _directory(conn, create=True)
    dest = root / (ref["sha256"] + ".json.gz")
    fd, tmp = tempfile.mkstemp(prefix=".pending-", dir=root)
    try:
        with os.fdopen(fd, "wb") as handle:
            with gzip.GzipFile(fileobj=handle, mode="wb", mtime=0) as stream:
                stream.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp, dest, follow_symlinks=False)
        except FileExistsError:
            pass  # never replace an immutable object, verify existing object
        if read(conn, name, ref) != raw:
            raise ValueError("Cold archive roundtrip mismatch")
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
    return json.dumps(ref, sort_keys=True, separators=(",", ":"))
