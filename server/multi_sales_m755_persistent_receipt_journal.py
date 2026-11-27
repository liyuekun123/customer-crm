"""M755 persistent fictional receipt journal; no production integrations."""
import hashlib
import hmac
import json
import sqlite3
import time
from multi_sales_m753_durable_intent_ledger import Ledger,LedgerDenied

PREFIX=b"m755:fake:receipt:v1\0"
def sign(key,body):
    return hmac.new(key,PREFIX+json.dumps(body,sort_keys=True,separators=(",",":")).encode(),hashlib.sha256).hexdigest()
def make_receipt(key,*,identity,account,message_id,version,payload_hash,nonce,verdict,source="fictional-smtp-auditor"):
    body=dict(identity=identity,account=account,message_id=message_id,version=version,
              payload_hash=payload_hash,nonce=nonce,verdict=verdict,source=source)
    return dict(body=body,signature=sign(key,body))
class Journal(Ledger):
    def __init__(self,path):
        super().__init__(path)
        with self._db() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS receipt_journal(
                nonce TEXT PRIMARY KEY, identity TEXT NOT NULL,
                account TEXT NOT NULL, message_id TEXT NOT NULL,
                version INTEGER NOT NULL, payload_hash TEXT NOT NULL,
                verdict TEXT NOT NULL, source TEXT NOT NULL,
                evidence_sha256 TEXT NOT NULL, recorded_at INTEGER NOT NULL)""")
    def apply(self,receipt,*,key,identity,account,message_id,version,payload_hash):
        if not isinstance(receipt,dict) or set(receipt)!={"body","signature"}:
            raise LedgerDenied("Malformed receipt")
        b=receipt["body"]
        if (not isinstance(b,dict) or set(b)!={"identity","account","message_id",
            "version","payload_hash","nonce","verdict","source"}
            or b["identity"]!=identity or b["account"]!=account
            or b["message_id"]!=message_id or b["version"]!=version
            or b["payload_hash"]!=payload_hash
            or account not in ("alex@example.test","iris@example.test")
            or not isinstance(identity,str) or not identity.endswith("@example.test")
            or not isinstance(message_id,str) or not message_id.endswith("@example.test>")
            or type(version)!=int or version<1
            or b["source"]!="fictional-smtp-auditor"
            or b["verdict"] not in ("accepted","not_found")
            or not isinstance(b["nonce"],str) or len(b["nonce"])<20
            or not isinstance(key,bytes) or len(key)!=32
            or not isinstance(receipt["signature"],str)
            or not hmac.compare_digest(receipt["signature"],sign(key,b))):
            raise LedgerDenied("Untrusted or mismatched receipt")
        digest=hashlib.sha256(json.dumps(receipt,sort_keys=True).encode()).hexdigest()
        with self._db() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                if c.execute("SELECT 1 FROM receipt_journal WHERE nonce=?",(b["nonce"],)).fetchone():
                    raise LedgerDenied("Persistent nonce replay")
                row=c.execute("SELECT state,payload_sha256 FROM intent WHERE identity=?",
                              (identity,)).fetchone()
                if not row or row!=("uncertain",payload_hash):
                    raise LedgerDenied("Intent state/payload mismatch")
                target="accepted" if b["verdict"]=="accepted" else "reconciled_not_sent"
                c.execute("""INSERT INTO receipt_journal VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (b["nonce"],identity,account,message_id,version,payload_hash,
                     b["verdict"],b["source"],digest,time.time_ns()))
                cur=c.execute("""UPDATE intent SET state=?,updated_at=?
                    WHERE identity=? AND state='uncertain' AND payload_sha256=?""",
                    (target,time.time_ns(),identity,payload_hash))
                if cur.rowcount!=1:raise LedgerDenied("Concurrent reconciliation")
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK");raise
        return {"state":target,"may_retry":False,
                "manual_reapproval_required":target=="reconciled_not_sent"}
