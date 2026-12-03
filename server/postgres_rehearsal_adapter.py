"""P2-3 isolated PostgreSQL contract. Never imported by production service.

No arbitrary DSN or TCP connection; only a freshly created private cluster
with an explicitly checked database/data directory. Explicit transactions,
named SQL, no replay or fallback. Not a full CRM driver.
"""
from contextlib import contextmanager
from pathlib import Path
import os
import stat

import database_access as A

ROLE="crm_rehearsal"
DATABASE="postgres"
PORT=55439


class Row:
    def __init__(self,names,values):
        self._names=names
        self._values=tuple(values)
    def keys(self):return self._names
    def __getitem__(self,key):
        return self._values[key] if isinstance(key,(int,slice)) else self._values[self._names.index(key)]
    def __iter__(self):return iter(self._values)
    def __len__(self):return len(self._values)


def row_factory(cursor):
    names=tuple(d.name for d in cursor.description) if cursor.description else ()
    return lambda values:Row(names,values)


def connect(root):
    import psycopg
    root=Path(root).resolve()
    if any(os.getenv(k) for k in ("PGHOSTADDR","PGSERVICE","PGSERVICEFILE")):
        raise RuntimeError("Ambient libpq endpoint overrides refused")
    if (os.environ.get("CRM_TEST_MODE")!="1" or root.parent!=Path("/tmp").resolve()
        or not root.name.startswith("crm-pg-rehearsal-")
        or root.stat().st_uid!=os.getuid() or stat.S_IMODE(root.stat().st_mode)&0o077
        or not (root/"REHEARSAL_ONLY").is_file()
        or (root/"REHEARSAL_ONLY").is_symlink()
        or (root/"socket").is_symlink()
        or (root/"data").is_symlink()):
        raise RuntimeError("Only isolated private rehearsal cluster permitted")
    c=psycopg.connect(host=str(root/"socket"),port=PORT,dbname=DATABASE,user=ROLE,
        connect_timeout=3,autocommit=True,row_factory=row_factory,
        options="-c statement_timeout=20000 -c lock_timeout=20000")
    try:
        r=c.execute("SELECT current_database(), current_user, current_setting('data_directory'), inet_server_addr()").fetchone()
        if tuple(r)!=(DATABASE,ROLE,str(root/"data"),None):
            raise RuntimeError("Unexpected rehearsal database identity")
        return c
    except BaseException:
        c.close()
        raise


def execute(conn,statement,**values):
    sql,args=statement.bind(values,dialect="postgresql")
    return conn.execute(sql,args)


def require_transaction(conn):
    if getattr(conn, "_is_pg_compat", False):
        return
    from psycopg.pq import TransactionStatus
    if conn.info.transaction_status!=TransactionStatus.INTRANS:
        raise RuntimeError("Explicit transaction required")


def lock_approval(conn):
    require_transaction(conn)
    # All owners and mode changes share the stable singleton row lock.
    # READ COMMITTED ensures the post-lock count observes prior commits.
    return conn.execute("SELECT mode,cap FROM approval_config WHERE id=1 FOR UPDATE").fetchone()


def pending_count(conn,owner=None):
    where=" WHERE e.approval_status='awaiting_approval' AND e.status NOT IN ('sent','cancelled') AND e.review_held_at IS NULL"
    if owner:
        return conn.execute("SELECT count(*) FROM email_outbox e JOIN customers c ON c.id=e.customer_id"+where+
            " AND COALESCE(NULLIF(e.sales_owner_user_id,''),c.owner_user_id)=%(owner)s",{"owner":owner}).fetchone()[0]
    return conn.execute("SELECT count(*) FROM email_outbox e"+where).fetchone()[0]


def admit(conn,owner,customer,email_id,stamp):
    mode,cap=lock_approval(conn)
    if conn.execute("SELECT owner_user_id FROM customers WHERE id=%s",(customer,)).fetchone()[0]!=owner:
        return "wrong_owner"
    if pending_count(conn,owner if mode=="per_account" else None)>=cap:return "cap"
    conn.execute("""INSERT INTO email_outbox(id,customer_id,sales_owner_user_id,status,approval_status,created_at)
        VALUES(%s,%s,%s,'draft','awaiting_approval',%s)""",(email_id,customer,owner,stamp))
    return "admitted"


def lease(conn,**v):
    require_transaction(conn)
    execute(conn,A.ENSURE_LEASE,account=v["account"],stream=v["stream"],folder=v["folder"])
    return execute(conn,A.CLAIM_LEASE,**v).rowcount


def bind_queue_role(conn,slot):
    require_transaction(conn)
    if slot not in (0,1):raise ValueError("unknown fixture slot")
    conn.execute("SET LOCAL ROLE q"+str(slot)+"_worker")
    conn.execute("SET LOCAL search_path TO q"+str(slot)+",pg_catalog")


def queue_claim(conn,slot,*,at,mode,email_id):
    # Per-mailbox namespaces, fixed allowlist; explicit-ID request waits for
    # locked row instead of treating SKIP LOCKED as "not present".
    bind_queue_role(conn,slot)
    if email_id is not None:
        row=conn.execute("""SELECT * FROM outbox WHERE status='scheduled' AND send_at_cst<=%s
            AND mode=%s AND external_id=%s FOR UPDATE""",(at,mode,email_id)).fetchone()
    else:
        row=execute(conn,A.QUEUE_DUE,at=at,mode=mode,email_id=None).fetchone()
    if row is None:return None
    changed=execute(conn,A.QUEUE_CLAIM,email_id=row["external_id"],mode=mode,attempt_at=at,updated_at=at).rowcount
    if changed!=1:raise RuntimeError("claim CAS refused")
    return row["external_id"]


def lock_error(exc):
    return getattr(exc,"sqlstate",None) in {"40001","40P01","55P03"}

def fts_token_text(value):
    """Candidate for known catalog terms/CJK; not a full unicode61 clone."""
    import search as S
    return " ".join(S.TOKEN.findall(S.fts_text(value)))
