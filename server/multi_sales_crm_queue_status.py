"""Read-only per-account queue state for CRM operator diagnostics."""
from __future__ import annotations
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
from pathlib import Path
from multi_sales_crm_scheduler_adapter import due_in_beijing

def inspect_account_queue_readonly(queue_path:Path,*,account_id:str,owner_user_id:str,sender:str,now=None):
    path=Path(queue_path)
    if not path.is_file():
        return {"account_id":account_id,"state":"not_enrolled","total":0,
                "queued_due":0,"queued_future":0,"uncertain":0,"cancelled":0}
    with closing(SQLITE.read_only(path,timeout=5)) as db:
        db.execute("PRAGMA query_only=ON")
        rows=db.execute("""SELECT send_at_beijing,state FROM m664_offline_handoffs
             WHERE account_id=? AND owner_user_id=? AND sender=?""",
             (account_id,owner_user_id,sender)).fetchall()
    counts={"queued_due":0,"queued_future":0,"uncertain":0,"cancelled":0}
    for when,state in rows:
        if state=="queued":
            counts["queued_due" if due_in_beijing(when,now=now) else "queued_future"]+=1
        elif state=="delivery_unknown":counts["uncertain"]+=1
        elif state=="cancelled":counts["cancelled"]+=1
    return {"account_id":account_id,"state":"observed","total":len(rows),**counts,
            "needs_manual_reconciliation":counts["uncertain"]>0,
            "send_enabled":False}
