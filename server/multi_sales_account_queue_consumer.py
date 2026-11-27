"""Account-bound queued mail consumer core, injectable SMTP, disabled in production.

Uses existing M664 per-account handoff rows. Transport injection is permitted
only for isolated tests; no production SMTP credential or network path exists.
"""
from __future__ import annotations
import os,sqlite3
from pathlib import Path

class ConsumerError(RuntimeError):pass

def consume_one(queue_path:Path,*,account_id:str,owner_user_id:str,sender:str,
                email_id:str,approval_check,transport,now_due_check):
    if os.environ.get("CRM_TEST_MODE")!="1":
        raise ConsumerError("Live SMTP consumer not commissioned")
    if not sender.endswith("@example.test"):
        raise ConsumerError("Only fictional sender accepted")
    path=Path(queue_path)
    if not path.exists():raise ConsumerError("Durable account queue missing")
    conn=sqlite3.connect(path,timeout=5,isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row=conn.execute("""SELECT slot,account_id,owner_user_id,sender,
                  approved_hash,send_at_beijing,state
                  FROM m664_offline_handoffs WHERE email_id=?""",(email_id,)).fetchone()
        if not row or row[1:4]!=(account_id,owner_user_id,sender):
            raise ConsumerError("Account-bound queued email not found")
        slot,_,_,_,digest,send_at,state=row
        if state!="queued":
            conn.commit()
            return {"state":state,"submitted":False}
        if approval_check(account_id,owner_user_id,email_id,digest,send_at) is not True:
            raise ConsumerError("Current human approval revoked or mismatched")
        if now_due_check(send_at) is not True:
            conn.commit()
            return {"state":"not_due","submitted":False}
        changed=conn.execute("""UPDATE m664_offline_handoffs
              SET state='delivery_unknown',revision=revision+1
              WHERE slot=? AND email_id=? AND state='queued'""",(slot,email_id)).rowcount
        if changed!=1:raise ConsumerError("Durable claim failed")
        conn.commit()  # Persist uncertain BEFORE entering SMTP transport.
        try:
            receipt=transport(sender,email_id,digest)
        except Exception:
            return {"state":"delivery_unknown","submitted":True,
                    "requires_manual_reconciliation":True}
        # Fake SMTP accepted receipt is not independent production proof.
        return {"state":"delivery_unknown","submitted":True,
                "fake_transport_receipt":bool(receipt),
                "requires_manual_reconciliation":True}
    except BaseException:
        if conn.in_transaction:conn.rollback()
        raise
    finally:conn.close()
