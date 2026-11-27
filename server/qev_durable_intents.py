"""Rollback-independent exact-recipient admission intents.

Files contain only normalized email and CRM identifiers, mode 0600; the
worker validates current persisted identity and consumes after DB commit.
No external requests, no commit of a caller's unrelated business writes.
"""
import hashlib,json,os,tempfile
from pathlib import Path

def directory(conn):
    main=next((r[2] for r in conn.execute("PRAGMA database_list") if r[1]=="main"),"")
    if not main:return None
    p=Path(main)
    return p.parent/(p.name+".qev_intents")

def remember(conn,addr,cid,contact_id):
    if not cid or not contact_id:return
    root=directory(conn)
    if root is None:return
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    data={"email":addr,"customer_id":str(cid),"contact_id":str(contact_id)}
    raw=json.dumps(data,sort_keys=True,separators=(",",":")).encode()
    dest=root/(hashlib.sha256(raw).hexdigest()+".json")
    if dest.exists():return
    fd,tmp=tempfile.mkstemp(prefix=".intent-",dir=root)
    try:
        with os.fdopen(fd,"wb") as f:
            f.write(raw);f.flush();os.fsync(f.fileno())
        os.replace(tmp,dest)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)

def drain(conn,limit=200):
    import quickemailverification_service as Q
    root=directory(conn)
    if root is None or not root.exists():return 0
    done=[]
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='contacts'").fetchone():return 0
    for path in sorted(root.glob("*.json"))[:limit]:
        if path.is_symlink():continue
        try:
            d=json.loads(path.read_text())
            addr=Q.normalize(d["email"])
            row=conn.execute("""SELECT co.email,co.is_do_not_send,co.verify_result,
                c.excluded,c.merged_into,c.source_primary,c.status,c.exclude_reason FROM contacts co JOIN customers c ON c.id=co.customer_id
                WHERE co.id=? AND co.customer_id=?""",(d["contact_id"],d["customer_id"])).fetchone()
            soft=False
            if row and row["excluded"] and row["source_primary"]=="Customer Intake" and row["status"]=="待背调":
                from customer_intake import HOLD
                soft=(row["exclude_reason"]==HOLD and bool(conn.execute(
                    """SELECT 1 FROM crm_intake_trial_jobs WHERE customer_id=? AND contact_id=?
                    AND outbox_id IS NULL AND (stage='qev_wait' OR (stage='needs_human' AND last_error LIKE 'copy_generation:qev_%'))""",
                    (d["customer_id"],d["contact_id"])).fetchone()))
            if row and addr and Q.normalize(row["email"])==addr and not row["is_do_not_send"] and (not row["excluded"] or soft) and not row["merged_into"] and row["verify_result"] not in ("退信","封禁","无MX","语法非法"):
                Q.gate(conn,addr,customer_id=d["customer_id"],contact_id=d["contact_id"],lane="durable_intent_replay")
            done.append(path)
        except (ValueError,KeyError,TypeError,OSError):
            # Retain malformed/unreadable intent for investigation.
            continue
    conn.commit()
    for path in done:path.unlink(missing_ok=True)
    return len(done)
