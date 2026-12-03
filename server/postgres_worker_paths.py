"""Explicit filesystem configuration for the existing PG worker ports.

No production path discovery, chmod of existing directories, or fallback.
"""
import os
import stat
from pathlib import Path


def private_directory(value, *, allow_missing_leaf=False):
    if not value:
        raise ValueError("Explicit PostgreSQL worker directory required")
    path=Path(value)
    if not path.is_absolute():
        raise ValueError("PostgreSQL worker directory must be absolute")
    try:
        info=path.lstat()
    except FileNotFoundError:
        if not allow_missing_leaf:
            raise ValueError("PostgreSQL worker directory missing") from None
        # A new leaf may only be created under an already-private parent.
        private_directory(path.parent)
        return path
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.getuid() or stat.S_IMODE(info.st_mode)&0o077:
        raise ValueError("PostgreSQL worker directory must be owned and private")
    return path
