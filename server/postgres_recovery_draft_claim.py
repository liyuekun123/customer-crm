"""Isolated durable recovery generation claim. Never invokes AI or sends.

Claims survive process loss and cannot be silently expired/reused. A future
atomic draft writer must consume or reconcile the claim; the claim role cannot
release it. The shared approval lock serializes admission with pending-draft
writers; claims are not pending drafts and final capacity must be checked again.
"""
import os
import secrets
import httpx
from psycopg.types.json import Jsonb
from postgres_qev_gate import RecoveryClaimEvidence
from postgres_recovery_draft_preflight import (
    GRANTS as READS, RecoveryDraftPort, RecoveryClaimPort, inspect_port,
)
from postgres_worker_preflight import missing_prerequisites
from approval_repository import PostgresApprovalRepository
import multi_sales_step4_transport as STEP4
import lanjing_qev_contact_recovery as R

TABLE="recovery_draft_claims"
FIELDS="job_id,customer_id,owner_user_id,claim_token,claimed_at,snapshot"
GRANTS={t:{"SELECT":cols} for t,cols in READS.items()}
GRANTS[TABLE]={"SELECT":FIELDS,"INSERT":FIELDS}
# Technical contract for the private rehearsal, not a production migration.
CONTRACT=[{"name":n,"type":"jsonb" if n=="snapshot" else "bigint" if n=="job_id" else "text",
           "pk":int(n=="job_id"),"notnull":True} for n in FIELDS.split(",")]

def _stable(snapshot):
    return {k:v for k,v in snapshot.items() if k!="approval_remaining"}

def read_admission(reader,job_id,*,transport,key):
    if os.environ.get("CRM_TEST_MODE")!="1" or type(transport) is not httpx.MockTransport or not isinstance(key,bytes) or len(key)<32:
        raise PermissionError("Synthetic signed receipt only")
    receipts={}
    with reader.transaction(read_only=True) as c:
        port=RecoveryDraftPort(c)
        if missing_prerequisites(c,"qev_draft_reader"):
            raise PermissionError("Missing recovery draft read privileges")
        def receipt(conn,uid,eid):
            value=STEP4.receipt(conn,uid,eid,transport=transport,key=key,repository=port)
            receipts[(uid,eid)]=value
            return value
        before=inspect_port(port,job_id,admission=True,receipt_fn=receipt)
    return before,receipts


def claim_isolated(reader,writer,job_id,*,transport,key):
    if os.environ.get("CRM_TEST_MODE")!="1" or type(transport) is not httpx.MockTransport or not isinstance(key,bytes) or len(key)<32:
        raise PermissionError("Synthetic generation claim only")
    # Fast duplicate/permission check before even the synthetic receipt.
    with writer.transaction(read_only=True) as c:
        RecoveryClaimEvidence(c)
        if missing_prerequisites(c,"qev_draft_claim"):
            raise PermissionError("Missing recovery claim privileges")
        if c.execute("SELECT 1 FROM recovery_draft_claims WHERE job_id=%s",(job_id,)).fetchone():
            raise RuntimeError("recovery_generation_claim_exists")
    before,receipts=read_admission(reader,job_id,transport=transport,key=key)
    token=secrets.token_hex(32)
    with writer.transaction() as c:
        port=RecoveryClaimPort(c)
        port._relation(TABLE)
        # Shared approval lock FIRST, then QEV lock. No external I/O inside.
        approval=PostgresApprovalRepository(c)
        approval.lock()
        port.qev_repo.admission_lock()
        if c.execute("SELECT 1 FROM recovery_draft_claims WHERE job_id=%s OR customer_id=%s",
                     (job_id,before["customer_id"])).fetchone():
            raise RuntimeError("recovery_generation_claim_exists")
        after=inspect_port(port,job_id,admission=True,approval=approval,
            receipt_fn=lambda conn,uid,eid:receipts[(uid,eid)])
        if _stable(before)!=_stable(after):
            raise RuntimeError("recovery_generation_snapshot_changed")
        if not approval.configured():
            raise RuntimeError("recovery_generation_capacity_config_required")
        mode=approval.config()["modes"]["email"]
        count=c.execute("""SELECT count(*) FROM recovery_draft_claims
            WHERE (%s='company' OR owner_user_id=%s)""",(mode,after["owner_user_id"])).fetchone()[0]
        if count>=after["approval_remaining"]:
            raise RuntimeError("recovery_generation_capacity_claimed")
        n=c.execute("""INSERT INTO recovery_draft_claims
            (job_id,customer_id,owner_user_id,claim_token,claimed_at,snapshot)
            VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (job_id,after["customer_id"],after["owner_user_id"],token,R.nowstr(),Jsonb(_stable(after)))).rowcount
        if n!=1:raise RuntimeError("recovery_generation_claim_exists")
    # Only confirmed commit returns a token. Unknown commit propagates.
    return {**after,"claim_token":token,"claim_committed":True,
            "synthetic_generation_permitted":True,"ai_authorized":False}
