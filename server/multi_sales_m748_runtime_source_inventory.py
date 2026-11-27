"""M748 read-only runtime source inventory; never a cutover authorization.

A source hash from disk is not a hash of code loaded by a running Python
process. The module explicitly reports this distinction and refuses any
attempt to derive send authorization from hashes or process timestamps.
"""
from __future__ import annotations
import hashlib
import os
from pathlib import Path
import stat

FILES=("scheduler.py","email_service.py","mailsmtp.py",
       "lanjing_writer_fence_m744.py","lanjing_read_bridge.py")

class InventoryError(ValueError):pass

def snapshot(*,root:Path,observed_pid:int,observed_start:str,
             runtime_report:dict|None=None):
    root=Path(root)
    if not root.is_dir() or root.is_symlink():
        raise InventoryError("Invalid source root")
    if type(observed_pid)!=int or observed_pid<1 or not isinstance(observed_start,str):
        raise InventoryError("Invalid observed process")
    files={}
    for name in FILES:
        p=root/name
        if p.is_symlink() or not p.is_file():
            raise InventoryError("Source inventory incomplete")
        before=p.stat()
        if not stat.S_ISREG(before.st_mode) or before.st_size>2_000_000:
            raise InventoryError("Unsafe source")
        with p.open("rb") as handle:
            content=handle.read(2_000_001)
        after=p.stat()
        if (len(content)>2_000_000 or before.st_ino!=after.st_ino
            or before.st_mtime_ns!=after.st_mtime_ns
            or before.st_size!=after.st_size):
            raise InventoryError("Source changed during inventory")
        files[name]={"sha256":hashlib.sha256(content).hexdigest(),
                     "size":len(content)}
    reported=runtime_report if isinstance(runtime_report,dict) else {}
    claimed=reported.get("source_sha256")
    exact=(isinstance(claimed,dict) and set(claimed)==set(FILES)
           and all(type(claimed.get(k)) is str
                   and claimed[k]==files[k]["sha256"] for k in FILES))
    # Even an exact runtime self-report can be fabricated by a stale or
    # compromised endpoint, and source files may have changed post-import.
    return {"ok":True,"observed_pid":observed_pid,
            "observed_start":observed_start,
            "source_files":files,
            "runtime_self_report_matches_disk":bool(exact),
            "runtime_self_report_authenticated":False,
            "loaded_bytecode_hash_proven":False,
            "all_processes_covered":False,
            "old_writer_quiesced_proven":False,
            "can_stop_4192":False,"can_send":False,
            "production_switch_ready":False,
            "smtp_messages_sent":0,"crm_writes":0,"queue_writes":0}
