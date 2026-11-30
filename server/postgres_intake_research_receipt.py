"""Private synthetic Intake phase journal. Never live transport or production.

Reserve before a transport call; persist its explicit response before applying
the original business settlement. The DB checkpoint is atomic with settlement.
Unknown outcomes and changed source inputs remain reviewable, not retried.
"""
import datetime as dt
import hashlib
import json
import os
import stat
import re
import fcntl
from contextlib import contextmanager
from pathlib import Path

import provider_result_receipt as IO
import services as SV
import shared_business_evidence as SHARED
from postgres_worker_paths import private_directory
from postgres_writer_consistency import acquire
from postgres_intake_research_result import (
    ROLE,ResultPort,PendingMigration,settle_identity_isolated,
    settle_official_isolated,settle_shared_phase_isolated)
import lanjing_intake_research_service as R
import crm_contact_research_service as C

ACTOR="p3_intake_research_receipt"
MAX_BYTES=8*1024*1024

def digest(obj):
    return hashlib.sha256(IO._json_bytes(obj)).hexdigest()

def claim_key(job,phase):
    return digest([job["id"],job["customer_id"],job["attempts"],job["updated_at"],phase])

def snapshot(port,job):
    customer=port.customer(job["customer_id"])
    row=port._query("SELECT * FROM crm_intake_research_jobs WHERE id=%s AND customer_id=%s",job["id"],job["customer_id"]).fetchone()
    return digest({"customer":dict(customer) if customer else None,
                   "research":dict(row) if row else None,
                   "inputs":port.receipt_context(job["customer_id"])})

class _RequestProjected(Exception):
    def __init__(self,args,kwargs):
        self.request={"identity":args[0],"options":kwargs}


def original_request(port,job,phase,shared):
    """Project exactly the original request, without network or persistence."""
    customer=port.customer(job["customer_id"])
    if not customer:raise PendingMigration("Missing customer for research request")
    customer=dict(customer)
    if phase=="official":
        return C.research_customer_contacts(port.conn,job["customer_id"],allow_intake_hold=True,
            allow_official_referral=True,repository=port,request_only=True,
            shared_transport_recovery=shared,**R.original_official_options(job["last_error"]))
    if phase=="shared":
        allowed=SHARED.sources(port.conn,customer["country"],repository=port)
        return {"extra_urls":R._shared_source_hints(port.conn,job["id"],job["customer_id"],repository=port),
                "search_queries":SHARED.original_search_queries(customer,allowed),"allowed_sources":allowed,
                "cached_ready":SHARED.stored(port.conn,customer,repository=port)["ready"]}
    def capture(*args,**kwargs):raise _RequestProjected(args,kwargs)
    try:
        if job["last_error"]=="v3_intake_country_recheck":
            from lanjing_intake_dependency_recovery import recover_known_domain_country
            outcome=recover_known_domain_country(port.conn,customer,resolver=capture,repository=port)
        else:
            outcome=R.resolve_missing_domain(port.conn,customer,resolver=capture,repository=port,
                strategy=R.original_domain_strategy(job["last_error"]))
    except _RequestProjected as projected:return projected.request
    return {"no_external_request":outcome}


class PhaseReceipt:
    def __init__(self,data):
        self.data=data
        self.key=claim_key(data["job"],data["phase"])
        self.response_digest=digest(data)

    def guard(self,port,job):
        if job!=self.data["job"]:raise PendingMigration("Receipt claim mismatch")
        if port.receipt_checkpoint(job["id"],self.key):
            raise PendingMigration("Receipt already settled; reconcile checkpoint")
        if snapshot(port,job)!=self.data["snapshot"] or original_request(port,job,self.data["phase"],self.data["shared"])!=self.data["request"]:
            raise PendingMigration("Research inputs changed during execution; preserve receipt for review")

    def complete(self,port,result):
        SV.log_change(port.conn,"crm_intake_research_jobs",self.data["job"]["id"],
            "isolated_phase_receipt",None,self.key,
            reason="private synthetic phase settlement; not a live transport receipt",actor=ACTOR,
            evidence={"digest":self.response_digest,"phase":self.data["phase"],"job":self.data["job"],"current":self.data["current"],"shared":self.data["shared"],"created":self.data["created"],"result":result,"post_snapshot":snapshot(port,self.data["job"])},
            write_row=port.audit_row)
        return result

class ReceiptStore:
    def __init__(self,pool):
        if os.environ.get("CRM_TEST_MODE")!="1" or pool.role!=ROLE or R.SCOPE.active_company()!="LANJING":
            raise PermissionError("Private Intake receipt role required")
        root=private_directory(pool.root)
        if not (root/"REHEARSAL_ONLY").is_file():raise PermissionError("Private cluster required")
        self.pool=pool
        self.root=root/"intake_research_receipts"
        self.root.mkdir(mode=0o700,exist_ok=True)
        private_directory(self.root)

    @contextmanager
    def _locked(self,key):
        if not isinstance(key,str) or not re.fullmatch(r"[0-9a-f]{64}",key):raise ValueError("Invalid phase receipt key")
        path=self.root/(key+".lock")
        fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077:
                raise PermissionError("Invalid receipt lock")
            fcntl.flock(fd,fcntl.LOCK_EX)
            yield self.root/(key+".json")
        finally:os.close(fd)

    def _write(self,path,data):
        encoded=IO._json_bytes({"data":data,"sha256":digest(data)})
        if len(encoded)>MAX_BYTES:raise ValueError("Synthetic research receipt exceeds limit")
        IO._write_atomic(path,encoded)

    def _load(self,path):
        info=path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077 or info.st_size>MAX_BYTES:
            raise ValueError("Invalid research receipt file")
        env=IO._read_json(path)
        data=env["data"]
        if digest(data)!=env["sha256"] or data["kind"]!="synthetic_intake_phase_v1" or data["phase"] not in ("identity","official","shared") or path.stem!=claim_key(data["job"],data["phase"]) or data["state"] not in ("reserved","response"):
            raise ValueError("Invalid research receipt envelope")
        return data

    def reserve(self,job,phase,*,current,shared=False,previous=None,created=0):
        if phase not in ("identity","official","shared"):raise ValueError("Unknown research phase")
        if shared and (not SHARED.enabled() or job.get("last_error")!=SHARED.QUEUED):raise PendingMigration("Original shared claim required")
        key=claim_key(job,phase)
        with self._locked(key) as path:
            if path.exists() or path.is_symlink():raise PendingMigration("Existing receipt; reconcile rather than re-execute")
            with self.pool.transaction() as c:
                acquire(c)
                port=ResultPort(c)
                if port.receipt_checkpoint(job["id"],key):raise PendingMigration("Receipt already settled")
                prior=None
                if previous:
                    checkpoint=port.receipt_checkpoint(job["id"],previous)
                    if not checkpoint:raise PendingMigration("Missing preceding committed phase")
                    prior=json.loads(checkpoint[0])
                    if prior["post_snapshot"]!=snapshot(port,job):raise PendingMigration("Preceding phase inputs changed")
                if phase=="shared":
                    if not shared or not SHARED.enabled() or not prior or prior["phase"] not in ("identity","official") or prior["result"]["action"] not in ("shared_pending","researched"):
                        raise PendingMigration("Shared phase requires committed original research")
                    if prior["result"]["action"]=="shared_pending":port.running(job)
                    else:
                        row=port._query("SELECT status,attempts,updated_at,last_error FROM crm_intake_research_jobs WHERE id=%s AND customer_id=%s",job["id"],job["customer_id"]).fetchone()
                        if not row or tuple(row)!=("done",job["attempts"],prior["result"]["shared_completed_at"],None):raise PendingMigration("Shared predecessor superseded")
                else:
                    port.running(job)
                    if previous and (phase!="official" or prior["phase"]!="identity" or prior["result"].get("job")!=job):raise PendingMigration("Invalid identity continuation")
                if phase=="identity" and job.get("last_error")!="v3_intake_country_recheck":
                    SV.log_change(c,"crm_intake_research_jobs",job["id"],"domain_resolution_started",None,R.now_str(),
                        reason="记录本轮官网核验开始时间，用于识别研究执行期间到达的新来源证据",
                        actor="lanjing_intake_research_worker",write_row=port.audit_row)
                data={"kind":"synthetic_intake_phase_v1","state":"reserved","job":job,"phase":phase,
                      "current":current.isoformat(),"shared":bool(shared),"previous":previous,"prior":prior,
                      "created":created,"snapshot":snapshot(port,job),"request":original_request(port,job,phase,shared)}
                self._write(path,data)
        return key

    def request(self,key):
        with self._locked(key) as path:
            return self._load(path)["request"]

    def checkpoint(self,job,phase):
        key=claim_key(job,phase)
        with self.pool.transaction(read_only=True) as c:
            row=ResultPort(c).receipt_checkpoint(job["id"],key)
            return json.loads(row[0]) if row else None

    def record(self,key,response):
        if type(response) is not dict:raise ValueError("Explicit synthetic transport response required")
        with self._locked(key) as path:
            data=self._load(path)
            if data["state"]=="response":
                if data["response"]!=response:raise PendingMigration("Conflicting research receipt")
            else:self._write(path,{**data,"state":"response","response":response})

    def settle(self,key):
        with self._locked(key) as path:
            data=self._load(path)
            if data["state"]!="response":raise PendingMigration("Research outcome unknown; no automatic re-execution")
            receipt=PhaseReceipt(data)
            job=data["job"]
            with self.pool.transaction(read_only=True) as c:
                row=ResultPort(c).receipt_checkpoint(job["id"],key)
                if row:
                    proof=json.loads(row[0])
                    if proof["digest"]!=receipt.response_digest:raise PendingMigration("Committed research receipt mismatch")
                    result=proof["result"]
                else:result=None
            if result is None:
                current=dt.datetime.fromisoformat(data["current"])
                if data["phase"]=="identity":
                    result=settle_identity_isolated(self.pool,job,current=current,fixture_resolution=data["response"],shared_fixture=data["shared"],receipt=receipt)
                elif data["phase"]=="official":
                    result=settle_official_isolated(self.pool,job,current=current,fixture_pages=data["response"],shared_fixture=data["shared"],receipt=receipt)
                else:
                    phase=data["prior"]["result"]
                    result=settle_shared_phase_isolated(self.pool,job,phase=phase,adopt=data["prior"]["phase"]=="identity" and phase.get("reason")=="domain_unverified",
                         fixture_profiles=data["response"],created=data["created"],receipt=receipt)
            # The DB phase checkpoint is committed before journal removal.
            path.unlink()
            return result


    def replay(self):
        """Recover completed responses only; unknown/corrupt state fails closed."""
        outcomes={}
        for path in sorted(self.root.glob("*.json")):
            data=self._load(path)
            if data["state"]=="reserved":
                outcomes[path.stem]={"action":"outcome_unknown"}
                continue
            outcomes[path.stem]=self.settle(path.stem)
        return outcomes


def startup_with_receipts_isolated(claim_pool,result_pool,*,current,fixture_responses=None):
    """Reconcile explicit receipts before original startup's abandoned-claim scan.

    This isolated entry fails closed on an unknown/stale receipt. Final production
    per-job scheduling, alerting and cross-process startup coordination are not
    inferred from this rehearsal entry.
    """
    from postgres_intake_research_claim import ROLE as CLAIM_ROLE,startup_and_claim_isolated
    if claim_pool.role!=CLAIM_ROLE or claim_pool.root.resolve()!=result_pool.root.resolve():
        raise PermissionError("Same private cluster claim and receipt roles required")
    if fixture_responses is not None and type(fixture_responses) is not dict:raise ValueError("Explicit synthetic responses by job required")
    journal=ReceiptStore(result_pool)
    recovered=journal.replay()
    if any(x["action"]=="outcome_unknown" for x in recovered.values()):
        return {"action":"receipt_review","recovered_receipts":recovered,"sent":False}
    # A pending continuation must be explicitly resumed rather than discarded
    # by the original stale-claim normalizer. Inspect committed phase markers
    # as well as outstanding journal files.
    continuation=None
    with result_pool.transaction(read_only=True) as c:
        port=ResultPort(c)
        rows=port._query("""SELECT l.entity_id,l.evidence_json FROM change_log l
            JOIN crm_intake_research_jobs j ON j.id=l.entity_id
            WHERE l.entity='crm_intake_research_jobs' AND l.actor=%s
            AND l.field='isolated_phase_receipt'
            AND NOT EXISTS(SELECT 1 FROM change_log n WHERE n.entity=l.entity
                AND n.entity_id=l.entity_id AND n.actor=l.actor AND n.field=l.field AND n.id>l.id)
            AND j.status IN ('running','done')""",ACTOR).fetchall()
        for row in rows:
            proof=json.loads(row["evidence_json"])
            outcome=proof["result"]
            if (outcome.get("action") in ("domain_verified","shared_pending") or
                (proof["phase"]=="official" and "shared_completed_at" in outcome)):
                continuation=proof
                break
    if continuation:
        jid=continuation["job"]["id"]
        if fixture_responses is None or jid not in fixture_responses:
            return {"action":"receipt_continuation_required","job_id":jid,"recovered_receipts":recovered,"sent":False}
        return {**execute_claim_isolated(result_pool,continuation["job"],current=dt.datetime.fromisoformat(continuation["current"]),
                fixtures=fixture_responses[jid],created=continuation["created"]),"recovered_receipts":recovered}
    result=startup_and_claim_isolated(claim_pool,current=current)
    if result.get("job") and fixture_responses is not None and result["job"]["id"] in fixture_responses:
        return {**execute_claim_isolated(result_pool,result["job"],current=current,
            fixtures=fixture_responses[result["job"]["id"]],created=result["enqueued"]),"recovered_receipts":recovered}
    return {**result,"recovered_receipts":recovered}


def execute_claim_isolated(pool,job,*,current,fixtures,created=0):
    """Automatic original phase continuation using explicit synthetic responses.

    Never re-execute a reserved unknown response. Reuse committed checkpoints;
    never construct an external result or perform live IO.
    """
    if type(fixtures) is not dict:raise ValueError("Explicit synthetic phase responses required")
    journal=ReceiptStore(pool)
    shared=SHARED.enabled() and job.get("last_error")==SHARED.QUEUED
    phase="identity" if not job["customer_snapshot"].get("domain") or job.get("last_error")=="v3_intake_country_recheck" else "official"
    previous=None
    executed=[];reused=[]
    for _ in range(3):
        key=claim_key(job,phase)
        path=journal.root/(key+".json")
        checkpoint=journal.checkpoint(job,phase)
        if path.exists() or path.is_symlink():
            result=journal.settle(key)
            reused.append(phase)
        elif checkpoint:
            result=checkpoint["result"]
            reused.append(phase)
        else:
            if phase not in fixtures:
                return {"action":"fixture_required","phase":phase,"job":job,"previous":previous,"executed":executed,"reused":reused,"sent":False}
            key=journal.reserve(job,phase,current=current,shared=shared,previous=previous,created=created)
            journal.record(key,fixtures[phase])
            result=journal.settle(key)
            executed.append(phase)
        previous=key
        if phase=="identity" and result["action"]=="domain_verified":
            job=result["job"]
            phase="official"
        elif shared and phase in ("identity","official") and (result["action"]=="shared_pending" or "shared_completed_at" in result):
            phase="shared"
        else:
            return {**result,"executed":executed,"reused":reused}
    raise PendingMigration("Original research continuation exceeded phase bound")
