"""Rollback-independent exact-recipient admission intents.

Files contain only normalized email and CRM identifiers, mode 0600; the
worker validates current persisted identity and consumes after DB commit.
No external requests, no commit of a caller's unrelated business writes.
"""
import hashlib,json,os,tempfile
from pathlib import Path

def directory(conn,*,repository=None,configured_path=None):
    if repository is not None and repository.conn is not conn:
        raise ValueError("Intent repository connection mismatch")
    if repository is not None and repository.index:
        from postgres_worker_paths import private_directory
        return private_directory(configured_path,allow_missing_leaf=True)
    if configured_path is not None:raise ValueError("SQLite intent directory derives from database path")
    main=next((r[2] for r in conn.execute("PRAGMA database_list") if r[1]=="main"),"")
    if not main:return None
    p=Path(main)
    return p.parent/(p.name+".qev_intents")

def remember(conn,addr,cid,contact_id,*,repository=None,configured_path=None):
    if not cid or not contact_id:return
    root=directory(conn,repository=repository,configured_path=configured_path)
    if root is None:return
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    if repository is not None and repository.index:
        from postgres_worker_paths import private_directory
        private_directory(root)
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

def _current_intent_address(conn,d,*,repository):
    """Original current-contact check; read-only, not replay authorization."""
    import quickemailverification_service as Q
    if repository.conn is not conn:raise ValueError("Intent repository connection mismatch")
    addr=Q.normalize(d["email"])
    row=repository.query("intent_contact",d["contact_id"],d["customer_id"]).fetchone()
    soft=False
    if row and row["excluded"] and row["source_primary"]=="Customer Intake" and row["status"]=="待背调":
        from customer_intake import HOLD
        soft=(row["exclude_reason"]==HOLD and bool(repository.query("intent_intake_hold",d["customer_id"],d["contact_id"]).fetchone()))
    if row and addr and Q.normalize(row["email"])==addr and not row["is_do_not_send"] and (not row["excluded"] or soft) and not row["merged_into"] and row["verify_result"] not in ("退信","封禁","无MX","语法非法"):
        return addr
    return None


def drain(conn,limit=200):
    from qev_repository import QEVRepository
    root=directory(conn)
    if root is None or not root.exists():return 0
    repo=QEVRepository(conn)
    if not repo.query("intent_contacts_table").fetchone():return 0
    done=_process_batch(conn,root,limit,repository=repo)
    return _commit_and_remove(conn.commit,done)


def _process_batch(conn,root,limit,*,repository,pg_evidence=None):
    """Original batch processing; caller owns commit and file consumption.

    PG replay requires the explicit isolated evidence role. Never discard
    a valid intent on an unsupported backend.
    """
    import quickemailverification_service as Q
    if repository.conn is not conn:raise ValueError("Intent repository connection mismatch")
    done=[]
    for path in sorted(root.glob("*.json"))[:limit]:
        if path.is_symlink():continue
        try:
            d=json.loads(path.read_text())
            addr=_current_intent_address(conn,d,repository=repository)
        except (ValueError,KeyError,TypeError,OSError):
            # Retain malformed/unreadable intent for investigation.
            continue
        if addr and repository.index and (pg_evidence is not None or not getattr(conn,"_is_pg_compat",False)):
            if pg_evidence is None:
                raise NotImplementedError("PostgreSQL durable intent gate not integrated")
            from postgres_qev_gate import _replay_gate
            # Gate failures are not malformed files. Abort the transaction,
            # preserving all intents rather than committing a partial batch.
            _replay_gate(conn,addr,d["customer_id"],d["contact_id"],repo=repository,evidence=pg_evidence,root=root)
        elif addr:
            try:
                Q.gate(conn,addr,customer_id=d["customer_id"],contact_id=d["contact_id"],lane="durable_intent_replay")
            except (ValueError,KeyError,TypeError,OSError):
                continue
        done.append(path)
    return done


def _commit_and_remove(commit,done):
    """Remove already-processed files only after confirmed commit."""
    commit()
    for path in done:path.unlink(missing_ok=True)
    return len(done)
