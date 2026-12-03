"""Private isolated QEV response journal. No credentials or raw HTTP body.

A committed reservation without a confirmed response remains in flight.
A complete journal can settle the exact attempt without a second API call.
"""
import hashlib
import os
from datetime import datetime
from pathlib import Path

from postgres_worker_paths import private_directory
from qev_repository import QEVRepository
import provider_result_receipt as R
import quickemailverification_service as Q


class ReceiptStore:
    def __init__(self,pool,session):
        if os.environ.get("CRM_TEST_MODE")!="1" or pool.role!="p3_qev_worker":
            raise PermissionError("Private QEV worker required")
        root=private_directory(pool.root)
        if not (root/"REHEARSAL_ONLY").is_file():
            raise PermissionError("Private QEV cluster required")
        self.root=root/"qev_result_receipts"
        self.root.mkdir(mode=0o700,exist_ok=True)
        private_directory(self.root)
        self.session=session

    def record(self,addr,attempt_id,requested_at,status,reason,evidence,http_status,policy):
        completed=Q._now().strftime("%Y-%m-%d %H:%M:%S")
        data=dict(email=addr,attempt_id=int(attempt_id),requested_at=requested_at,
                  completed_at=completed,status=status,reason=reason,evidence=evidence,
                  http_status=http_status,technical_attempts=policy["technical_attempts"])
        envelope={"data":data,"sha256":hashlib.sha256(R._json_bytes(data)).hexdigest()}
        path=self.root/(str(attempt_id)+".json")
        if path.exists():
            if R._read_json(path)!=envelope:raise RuntimeError("QEV response receipt conflict")
        else:R._write_atomic(path,R._json_bytes(envelope))
        self.settle(path)

    def _load(self,path):
        if path.is_symlink() or path.stat().st_size>32768:
            raise ValueError("Invalid QEV response receipt")
        envelope=R._read_json(path)
        d=envelope["data"]
        if (hashlib.sha256(R._json_bytes(d)).hexdigest()!=envelope["sha256"]
            or type(d["attempt_id"]) is not int or d["attempt_id"]<1
            or path.name!=str(d["attempt_id"])+".json"
            or Q.normalize(d["email"])!=d["email"]
            or d["status"] not in ("passed","blocked","uncertain","retry")
            or type(d["technical_attempts"]) is not int or d["technical_attempts"]<0
            or datetime.fromisoformat(d["completed_at"])<datetime.fromisoformat(d["requested_at"])):
            raise ValueError("Invalid QEV response receipt")
        e=d["evidence"]
        if d["status"]=="retry":
            if e is not None:raise ValueError("Invalid QEV retry receipt")
        else:
            if not isinstance(e,dict) or d["http_status"]!=200:
                raise ValueError("Invalid QEV verdict receipt")
            status,reason,normalized=Q._interpret({"success":True,"email":d["email"],"result":e["verdict"],
                "safe_to_send":e["safe_to_send"],"accept_all":e["accept_all"],"role":e["role_email"],
                "disposable":e["disposable"],"did_you_mean":e["suggestion"],"reason":d["reason"]},d["email"])
            if (status,reason,normalized)!=(d["status"],d["reason"],e):
                raise ValueError("Invalid QEV verdict receipt")
        return d

    def settle(self,path):
        try:d=self._load(path)
        except FileNotFoundError:return False
        with self.session.transaction() as c:
            repo=QEVRepository(c,dialect="postgresql")
            repo.admission_lock()
            row=c.execute("SELECT email,requested_at,result,reason,status_code FROM crm_qev_api_audit WHERE id=%s",
                          (d["attempt_id"],)).fetchone()
            if not row or tuple(row[:2])!=(d["email"],d["requested_at"]):
                raise RuntimeError("QEV response receipt claim mismatch")
            if row[2]=="in_flight":
                if not repo.current_api_claim(d["email"],d["attempt_id"]):
                    raise RuntimeError("QEV response receipt superseded")
                prior=repo.query("attempts",d["email"]).fetchall()[:-1]
                technical=sum(a["reason"] in Q.TRANSIENT_REASONS for a in prior)
                if technical!=d["technical_attempts"]:
                    raise RuntimeError("QEV response receipt attempt history mismatch")
                Q._persist_api_result(c,d["email"],d["attempt_id"],d["status"],d["reason"],d["evidence"],
                    d["http_status"],{"technical_attempts":technical},repository=repo,completed_at=d["completed_at"])
                applied=True
            else:
                e=d["evidence"] or {}
                expected=(e.get("verdict"),e.get("safe_to_send"),e.get("accept_all"),e.get("role_email"),e.get("disposable"),
                          d["reason"] if d["evidence"] else None,None if d["evidence"] else d["reason"],d["completed_at"])
                proof=repo.query("attempt_evidence",d["attempt_id"]).fetchone()
                if tuple(row[2:])!=(d["status"],d["reason"],d["http_status"]) or not proof or tuple(proof)!=expected:
                    raise RuntimeError("QEV completed response receipt mismatch")
                applied=False
        # Only confirmed commit, or independently matching completed evidence,
        # permits journal deletion. A concurrent replayer is harmless.
        path.unlink(missing_ok=True)
        return applied

    def replay(self):
        recovered=0
        for path in sorted(self.root.glob("*.json")):
            # Corruption is a fail-closed startup blocker, never a reason to
            # delete a receipt or buy the same verification again.
            recovered+=int(self.settle(path))
        return recovered
