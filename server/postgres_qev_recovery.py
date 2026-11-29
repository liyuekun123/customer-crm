"""Isolated invalid-QEV recovery decision worker; no draft/approval/send authority."""
import os
from postgres_qev_gate import RecoveryEvidence, _replay_gate
from postgres_worker_paths import private_directory
from qev_repository import QEVRepository
import lanjing_qev_contact_recovery as R
from lanjing_recipient_purpose_recovery import REASON
from temporary_delivery_policy import PAUSE_MARKER, RECOVERY_REASON


def reconcile_invalid(pool, *, configured_path, limit=20, seed=True):
    if os.environ.get("CRM_TEST_MODE")!="1":
        raise PermissionError("Isolated recovery only")
    root=private_directory(configured_path,allow_missing_leaf=True)
    with pool.transaction() as c:
        evidence=RecoveryEvidence(c)
        repo=QEVRepository(c,dialect="postgresql")
        repo.admission_lock()
        created=R.backfill_invalid(c,repository=repo)["created"] if seed else 0
        rows=repo.recovery_due(R.nowstr(),max(1,min(int(limit),100)),exclude_reasons=(REASON,RECOVERY_REASON))
        results=[]
        for row in rows:
            job=dict(row)
            # The entire batch rolls back on DB failure; do not overwrite a
            # concurrent state with a generic retry or consume a paid call.
            result=R._advance_one(c,job,repo=repo,evidence=evidence,
                admit=lambda email,cid,contact:_replay_gate(c,email,cid,contact,repo=repo,evidence=evidence,root=root),
                paused=lambda cid:bool(repo.query("recovery_pause",cid,PAUSE_MARKER+"%").fetchone()),
                queue=lambda j:R._queue_research_record(c,j,repository=repo))
            results.append({"customer_id":job["customer_id"],"state":result["state"],"job_id":job["id"]})
    return {"created":created,"processed":len(results),"items":results,"sent":False,"approved":False,"ai_called":False,"qev_called":False}
