"""M752 isolated cross-process writer fence and uncertain-delivery simulator.

Only temporary fictional files. This does not control any real SMTP writer.
"""
import fcntl
import json
import os
from pathlib import Path
import tempfile
from contextlib import contextmanager

class FenceDenied(RuntimeError):pass

def root_checked(root):
    p=Path(root).resolve()
    t=Path(tempfile.gettempdir()).resolve()
    if os.environ.get("CRM_TEST_MODE")!="1" or p==t or t not in p.parents:
        raise FenceDenied("Synthetic temporary fixtures only")
    return p

@contextmanager
def fence(root,*,exclusive=False,nonblocking=False):
    p=root_checked(root)
    if not p.is_dir():raise FenceDenied("Missing fixture")
    lock=p/"fictional.lock"
    if lock.is_symlink():raise FenceDenied("Symlink refused")
    fd=os.open(lock,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        flags=fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        if nonblocking:flags|=fcntl.LOCK_NB
        try:fcntl.flock(fd,flags)
        except BlockingIOError:raise FenceDenied("Another writer owns fence") from None
        try:yield
        finally:fcntl.flock(fd,fcntl.LOCK_UN)
    finally:os.close(fd)

def decide_delivery(*,phase,active_smtp,pending,delivery_unknown,all_writers_attested):
    if phase!="quiescing" or not all_writers_attested:
        return {"allow_new_writer":False,"reason":"writer_coverage_or_phase_unproven"}
    if any(type(v)!=int or v<0 for v in (active_smtp,pending,delivery_unknown)):
        return {"allow_new_writer":False,"reason":"invalid_queue_evidence"}
    if delivery_unknown:
        return {"allow_new_writer":False,"reason":"smtp_delivery_uncertain_manual_reconciliation"}
    if active_smtp or pending:
        return {"allow_new_writer":False,"reason":"legacy_work_not_drained"}
    return {"allow_new_writer":False,"reason":"synthetic_only_no_production_authority"}
