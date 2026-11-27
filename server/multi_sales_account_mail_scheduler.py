"""Account-specific approved handoff scheduler, backed by existing M664 ledger.

No real transport or production database access. Test-only orchestration.
"""
from __future__ import annotations
import os,sqlite3
from pathlib import Path
from multi_sales_account_queue_consumer import consume_one,ConsumerError

class WorkflowError(RuntimeError):pass

def _test_only():
    if os.environ.get("CRM_TEST_MODE")!="1":
        raise WorkflowError("Multi-account scheduler not commissioned")

def enqueue_verified(queue_path:Path,*,slot:str,email_id:str,account_id:str,
                     owner_user_id:str,sender:str,approved_hash:str,send_at_beijing:str,
                     approval_check):
    """Revalidate frozen CRM approval, then atomically upsert M664 queue."""
    _test_only()
    if not sender.endswith("@example.test") or not approved_hash or not send_at_beijing:
        raise WorkflowError("Invalid fictional handoff")
    if approval_check(account_id,owner_user_id,email_id,approved_hash,send_at_beijing) is not True:
        raise WorkflowError("Approval or owner binding not verified")
    with sqlite3.connect(queue_path,timeout=5,isolation_level=None) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            existing=db.execute("""SELECT slot,account_id,owner_user_id,sender,
              approved_hash,send_at_beijing,state FROM m664_offline_handoffs
              WHERE email_id=?""",(email_id,)).fetchone()
            expected=(slot,account_id,owner_user_id,sender,approved_hash,send_at_beijing)
            if existing:
                if existing[:6]!=expected:raise WorkflowError("Immutable handoff mismatch")
                state=existing[6]
            else:
                db.execute("""INSERT INTO m664_offline_handoffs
                (slot,email_id,account_id,owner_user_id,sender,approved_hash,
                 send_at_beijing,state,revision)
                VALUES(?,?,?,?,?,?,?,'queued',1)""",
                (slot,email_id,account_id,owner_user_id,sender,approved_hash,send_at_beijing))
                state="queued"
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return {"email_id":email_id,"state":state,"new":existing is None}

def cancel_unsubmitted(queue_path:Path,*,account_id:str,email_id:str):
    """Human revocation cancels only never-claimed jobs."""
    _test_only()
    with sqlite3.connect(queue_path,timeout=5,isolation_level=None) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            row=db.execute("SELECT state FROM m664_offline_handoffs WHERE email_id=? AND account_id=?",
                           (email_id,account_id)).fetchone()
            if row is None:raise WorkflowError("Account-bound job absent")
            if row[0]=="queued":
                db.execute("""UPDATE m664_offline_handoffs SET state='cancelled',
                    revision=revision+1 WHERE email_id=? AND account_id=? AND state='queued'""",
                    (email_id,account_id))
                state="cancelled"
            elif row[0]=="cancelled":state="cancelled"
            else:raise WorkflowError("SMTP claim already uncertain; manual reconciliation")
            db.commit()
            return state
        except BaseException:
            db.rollback()
            raise

def dispatch_due(queue_path:Path,*,account_id:str,owner_user_id:str,sender:str,
                 approval_check,now_due_check,transport,limit:int=20):
    """Bounded scheduler pass; no transport for other accounts or not-due jobs."""
    _test_only()
    if not isinstance(limit,int) or not 1<=limit<=50:raise WorkflowError("Invalid batch limit")
    with sqlite3.connect(queue_path) as db:
        ids=[r[0] for r in db.execute("""SELECT email_id FROM m664_offline_handoffs
          WHERE account_id=? AND owner_user_id=? AND sender=? AND state='queued'
          ORDER BY send_at_beijing,email_id LIMIT ?""",
          (account_id,owner_user_id,sender,limit))]
    results=[]
    for email_id in ids:
        try:
            result=consume_one(queue_path,account_id=account_id,owner_user_id=owner_user_id,
                sender=sender,email_id=email_id,approval_check=approval_check,
                now_due_check=now_due_check,transport=transport)
            results.append({"email_id":email_id,**result})
        except ConsumerError as exc:
            results.append({"email_id":email_id,"state":"blocked","reason":str(exc),
                            "submitted":False})
    return results
