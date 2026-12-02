"""Durable native Provider audit outbox.

SQLite writes may lose the race against the caller's business transaction.
The file outbox preserves the exact already-generated metadata, not the
prompt or response. Replaying it never invokes the model or a business task.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
from pathlib import Path

from provider_result_receipt import _write_atomic

LOG=logging.getLogger(__name__)
ID=re.compile(r"PCA-[0-9A-F]{16}\Z")
FIELDS=("audit_id","task_name","prompt_version","provider_mode","model",
        "refs","skill_routing","skills_loaded","skill_manifests",
        "execution_attribution","started_at","finished_at","receipt_source",
        "receipt_id","context_metrics","research_activity")


def root(settings):
    return Path(settings).parent/"provider_profile_state"/"antigravity-neon"/"audit_pending"


@contextlib.contextmanager
def locked(path,*,blocking=True):
    path.mkdir(parents=True,mode=0o700,exist_ok=True)
    fd=os.open(str(path/".lock"),os.O_CREAT|os.O_RDWR,0o600)
    with os.fdopen(fd,"a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|(0 if blocking else fcntl.LOCK_NB))
        yield


def submit(settings,meta,*,status,error,writer):
    """Persist before attempting SQL. SQL failure leaves an exact replay."""
    path=root(settings)
    aid=meta.get("audit_id","")
    if not ID.fullmatch(aid) or meta.get("provider_mode")!="antigravity":
        raise ValueError("native_audit_identity")
    payload={"meta":{k:meta[k] for k in FIELDS if k in meta},
             "status":status,"error":error}
    target=path/(aid+".json")
    try:
        with locked(path):
            _write_atomic(target,json.dumps(payload,ensure_ascii=False,allow_nan=False,
                sort_keys=True).encode("utf-8"))
            if writer(payload["meta"],status=status,error=error):
                target.unlink()
                return True
            return False
    except (OSError,ValueError,TypeError):
        # If local storage is itself unavailable, retain the original SQL
        # attempt and emit a content-free infrastructure error.
        LOG.error("native_provider_audit_outbox_unavailable")
        return writer(meta,status=status,error=error)


def flush(settings,writer,*,limit=20):
    path=root(settings)
    result={"replayed":0,"pending":0,"invalid":0}
    if not path.is_dir():return result
    if not any(path.glob("PCA-*.json")):return result
    try:
        with locked(path,blocking=False):
            files=sorted(path.glob("PCA-*.json"))
            for target in files[:max(0,min(100,limit))]:
                try:
                    if target.stat().st_size>512000:raise ValueError("oversize")
                    data=json.loads(target.read_text(encoding="utf-8"))
                    meta=data["meta"]
                    if (not ID.fullmatch(meta.get("audit_id",""))
                            or target.stem!=meta["audit_id"]
                            or meta.get("provider_mode")!="antigravity"
                            or set(meta)-set(FIELDS)):
                        raise ValueError("identity")
                    if not writer(meta,status=data["status"],error=data["error"]):
                        # Typically a writer lock; leave queued and stop.
                        break
                    target.unlink()
                    result["replayed"]+=1
                except (OSError,ValueError,KeyError,TypeError):
                    result["invalid"]+=1
            result["pending"]=sum(1 for _ in path.glob("PCA-*.json"))
    except BlockingIOError:
        result["pending"]=sum(1 for _ in path.glob("PCA-*.json"))
    except OSError:
        LOG.error("native_provider_audit_replay_unavailable")
    return result
