"""M750 opt-in read-only runtime evidence endpoint, never a cutover permit.

This is an ASGI handler factory for a future controlled release. Not mounted
in either currently running production service. Challenge is public and
untrusted; this endpoint never returns a signed stop ACK.
"""
from __future__ import annotations
from datetime import datetime,timezone
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat
import time
from starlette.responses import JSONResponse

CAPABILITY="m750-runtime-readonly-v1"
CHALLENGE=re.compile(r"^[A-Za-z0-9_-]{24,128}$")
FILES=("scheduler.py","email_service.py","mailsmtp.py",
       "lanjing_writer_fence_m744.py","lanjing_read_bridge.py")

def _hash(path,root):
    path=Path(path)
    if path.is_symlink() or not path.is_file() or path.parent.resolve()!=root:
        return None
    st=path.stat()
    if st.st_size>2_000_000 or stat.S_IMODE(st.st_mode)&0o022:
        return None
    raw=path.read_bytes()
    if path.stat().st_mtime_ns!=st.st_mtime_ns or len(raw)!=st.st_size:
        return None
    return hashlib.sha256(raw).hexdigest()

class ReadonlyRuntimeEvidence:
    def __init__(self,*,root,mailbox,boot_id=None):
        self.root=Path(root).resolve()
        self.mailbox=mailbox
        self.pid=os.getpid()
        self.boot_id=boot_id or secrets.token_hex(24)
        self.started_utc=datetime.now(timezone.utc).isoformat()
        self.started_monotonic_ns=time.monotonic_ns()
        self.import_fingerprints={name:_hash(self.root/name,self.root) for name in FILES}
        self.enabled=os.environ.get("LANJING_M750_RUNTIME_READONLY")=="1"
    async def endpoint(self,request):
        # Strict loopback-only; the deployment must ALSO restrict network access.
        client=getattr(request,"client",None)
        if not self.enabled or client is None or client.host not in ("127.0.0.1","::1"):
            return JSONResponse({"ok":False,"error":"disabled"},status_code=404)
        challenge=request.query_params.get("challenge","")
        if not CHALLENGE.fullmatch(challenge):
            return JSONResponse({"ok":False,"error":"invalid_challenge"},status_code=400)
        current={name:_hash(self.root/name,self.root) for name in FILES}
        return JSONResponse({
            "ok":True,"capability":CAPABILITY,
            "challenge_sha256":hashlib.sha256(challenge.encode()).hexdigest(),
            "mailbox":self.mailbox,"pid":self.pid,
            "boot_id":self.boot_id,
            "started_utc":self.started_utc,
            "started_monotonic_ns":self.started_monotonic_ns,
            "source_sha256_at_start":self.import_fingerprints,
            "source_sha256_now":current,
            "source_files_unchanged":all(
                current[k] is not None and current[k]==self.import_fingerprints[k]
                for k in FILES),
            "signed_process_identity":False,
            "loaded_bytecode_attested":False,
            "all_writer_paths_covered":False,
            "shared_fence_exclusive":False,
            "smtp_drained_attested":False,
            "can_stop_4192":False,"can_send":False,
            "production_switch_ready":False})
