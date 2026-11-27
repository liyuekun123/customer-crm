"""M754 fictional SMTP and signed external-evidence reconciliation.

Never retries an uncertain intent, even after an authenticated negative report.
"""
from __future__ import annotations
import hashlib
import hmac
import json
import time
from multi_sales_m753_durable_intent_ledger import LedgerDenied

DOMAIN=b"m754:fictional:receipt:v1\0"
def receipt(*,key,identity,payload_hash,verdict,issuer,nonce):
    if verdict not in ("accepted","not_found") or issuer!="fictional-smtp-auditor":
        raise LedgerDenied("Unsupported fictional evidence")
    body={"identity":identity,"payload_hash":payload_hash,"verdict":verdict,
          "issuer":issuer,"nonce":nonce}
    sig=hmac.new(key,DOMAIN+json.dumps(body,sort_keys=True).encode(),
                 hashlib.sha256).hexdigest()
    return {"body":body,"signature":sig}

def reconcile(ledger,identity,evidence,*,key,expected_payload,seen_nonces):
    if not isinstance(evidence,dict) or set(evidence)!={"body","signature"}:
        raise LedgerDenied("Malformed evidence")
    body=evidence["body"]
    if (not isinstance(body,dict) or set(body)!={
        "identity","payload_hash","verdict","issuer","nonce"}
        or body["identity"]!=identity or body["payload_hash"]!=expected_payload
        or body["issuer"]!="fictional-smtp-auditor"
        or body["verdict"] not in ("accepted","not_found")
        or not isinstance(body["nonce"],str) or len(body["nonce"])<20
        or body["nonce"] in seen_nonces or not isinstance(key,bytes)
        or len(key)!=32 or not isinstance(evidence["signature"],str)):
        raise LedgerDenied("Evidence identity or replay refused")
    sig=hmac.new(key,DOMAIN+json.dumps(body,sort_keys=True).encode(),
                 hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig,evidence["signature"]):
        raise LedgerDenied("Invalid evidence signature")
    with ledger._db() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            row=c.execute("SELECT state,payload_sha256 FROM intent WHERE identity=?",
                          (identity,)).fetchone()
            if not row or row[0]!="uncertain" or row[1]!=expected_payload:
                raise LedgerDenied("Reconciliation state/payload mismatch")
            target="accepted" if body["verdict"]=="accepted" else "reconciled_not_sent"
            c.execute("UPDATE intent SET state=?,updated_at=? WHERE identity=? AND state='uncertain'",
                      (target,time.time_ns(),identity))
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK");raise
    seen_nonces.add(body["nonce"])
    return {"state":target,"may_retry":False,
            "manual_reapproval_required":target=="reconciled_not_sent",
            "new_intent_required":target=="reconciled_not_sent"}

class FakeSMTP:
    def __init__(self):self.accepted=set()
    def deliver(self,identity,*,lose_ack=False):
        self.accepted.add(identity)
        if lose_ack:raise ConnectionError("ACK lost after fictional SMTP accepted")
        return True
