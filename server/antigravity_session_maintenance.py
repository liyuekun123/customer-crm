"""Explicit, receipt-bound local CLI conversation maintenance.

No global listing, age filters, arbitrary conversation ID or automatic
deletion. Only completed native CRM results can authorize a preview.
Cleanup is an explicit maintenance action, not an Agent capability.
"""
from pathlib import Path
import os
import re
import subprocess
import tempfile

import antigravity_business_runtime as NATIVE
import email_ai_provider as A
import provider_profiles as P

UUID=re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z")


def _run(exe,args):
    env={k:os.environ[k] for k in ("HOME","USER","LOGNAME","LANG","LC_ALL","TMPDIR") if k in os.environ}
    env["PATH"]="/usr/bin:/bin:/usr/sbin:/sbin"
    with tempfile.TemporaryDirectory(prefix="neon-session-maintenance-") as td:
        proc=subprocess.run([str(exe),"conversations","clean",*args],cwd=td,env=env,
            capture_output=True,text=True,timeout=20)
    # Never persist or expose CLI conversation titles or arbitrary text.
    return proc.returncode,proc.stdout+proc.stderr


def preview(settings,receipt_id,*,executable):
    data=NATIVE.load_completed_native_receipt(settings,receipt_id)
    cid=data.get("conversation_id")
    if not isinstance(cid,str) or not UUID.fullmatch(cid):
        raise A.ProviderResultUncertain("Neon 会话标识无效")
    exe=Path(executable)
    if not exe.is_absolute() or not exe.is_file() or not os.access(exe,os.X_OK):
        raise A.ProviderQuotaError("Neon CLI 不可用")
    with NATIVE.singleflight(P.quota_settings(settings,P.NEON_PROFILE)):
        code,out=_run(exe,["--dry-run",cid])
    matched=code==0 and cid in out and bool(re.search(r"\b1\s+conversation",out,re.I))
    return {"receipt_id":receipt_id,"matched_exactly_one":matched,"dry_run_only":True}
