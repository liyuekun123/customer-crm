"""M724: narrow on-disk privacy hardening for existing legacy SMTP queues.

Owner-only metadata mode change, NOT a queue migration. No chmod on any
unexpected path, symlink, wrong UID, malformed SQLite, or pending job.
All outbox rows, journal settings, SMTP processes, credentials and approval
records remain unchanged; no background queue operations run here.
"""
from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from multi_sales_mail_hub_outbound_m723 import PHYSICAL_QUEUES,TERMINAL


class QueuePermissionError(ValueError):
    pass


def _file_mode(path:Path)->dict:
    if path.is_symlink():
        raise QueuePermissionError("Queue path must not be a symlink")
    try: info=path.lstat()
    except OSError as exc:
        raise QueuePermissionError("Physical queue file unavailable") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid():
        raise QueuePermissionError("Queue file not regular or owner mismatch")
    return {"mode":stat.S_IMODE(info.st_mode),"uid":info.st_uid,
            "inode":info.st_ino,"device":info.st_dev}


def preflight(path:Path,*,expected:Path|None=None):
    """Read-only; call only on fixed and pinned physical queue."""
    path=Path(path)
    if expected is not None and path!=Path(expected):
        raise QueuePermissionError("Physical queue path unexpectedly changed")
    before=_file_mode(path)
    if before["mode"] not in (0o600,0o640,0o644):
        raise QueuePermissionError("Unexpected legacy permission mode")
    # SQLite WAL sidecars have independent modes. Require a coherent snapshot
    # of all recognized files; harden every existing one or none.
    names=[path,Path(str(path)+"-wal"),Path(str(path)+"-shm"),
           Path(str(path)+"-journal")]
    existing=[p for p in names if p.exists() or p.is_symlink()]
    proofs={str(p):_file_mode(p) for p in existing}
    if any(m["mode"] not in (0o600,0o640,0o644) for m in proofs.values()):
        raise QueuePermissionError("Unexpected queue sidecar permissions")
    try:
        with closing(sqlite3.connect(
            path.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as c:
            c.execute("PRAGMA query_only=ON")
            if c.execute("PRAGMA quick_check").fetchone()[0]!="ok":
                raise QueuePermissionError("Queue integrity check failed")
            statuses={str(k or "unknown"):int(n) for k,n in c.execute(
                "SELECT status,COUNT(*) FROM outbox GROUP BY status")}
            if any(k not in TERMINAL for k in statuses):
                raise QueuePermissionError(
                    "Active/unknown email job: permission release refused")
            total=sum(statuses.values())
    except (OSError,sqlite3.Error) as exc:
        raise QueuePermissionError("Cannot inspect existing queue") from exc
    return {"path":path,"files":proofs,"record_count":total,
            "status_counts":statuses,
            "needs_mode_hardening":any(x["mode"]!=0o600
                                       for x in proofs.values())}


def harden(path:Path,*,expected:Path|None=None)->dict:
    """Only owner on prevalidated queue file/sidecars; never replace files."""
    inspection=preflight(path,expected=expected)
    # If someone swaps a prechecked regular file, compare actual fstat inode
    # using O_NOFOLLOW before any mutation (lstat alone is insufficient).
    changed=[]
    for raw,previous in inspection["files"].items():
        item=Path(raw)
        flags=os.O_RDONLY
        if hasattr(os,"O_NOFOLLOW"):flags|=os.O_NOFOLLOW
        if hasattr(os,"O_CLOEXEC"):flags|=os.O_CLOEXEC
        try:
            fd=os.open(item,flags)
            try:
                current=os.fstat(fd)
                if (not stat.S_ISREG(current.st_mode)
                        or current.st_uid!=previous["uid"]
                        or current.st_ino!=previous["inode"]
                        or current.st_dev!=previous["device"]
                        or stat.S_IMODE(current.st_mode)!=previous["mode"]):
                    raise QueuePermissionError("Queue inode changed during audit")
                if stat.S_IMODE(current.st_mode)!=0o600:
                    os.fchmod(fd,0o600)
                    changed.append(item)
            finally:os.close(fd)
        except OSError as exc:
            raise QueuePermissionError("Cannot apply private queue mode") from exc
    after=preflight(path,expected=expected)
    if any(meta["mode"]!=0o600 for meta in after["files"].values()):
        raise QueuePermissionError("Queue permissions not private after hardening")
    return {"ok":True,"changed_files":len(changed),
            "records_preserved":after["record_count"],
            "queue_mode_private":True,"email_rows_written":0,
            "smtp_calls":0,"credentials_read":False}


def known_queues()->dict[str,Path]:
    return {address:Path(path) for address,(_port,path) in PHYSICAL_QUEUES.items()}
