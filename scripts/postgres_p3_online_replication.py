"""D2-D4 private synthetic online replication; never a production source/DSN."""
from contextlib import closing,contextmanager
import hashlib,json,math,os,sqlite3,time,uuid
from pathlib import Path
from postgres_p3_approval_schema import require_private_admin
from postgres_runtime_pool import RuntimePool,endpoint

ROLE="p3_cdc_replica"
TABLES=(
 ("customers",("id","name","owner"),("id",),
  "id TEXT NOT NULL PRIMARY KEY,name TEXT NOT NULL,owner TEXT NOT NULL",
  'id text COLLATE "C" PRIMARY KEY,name text NOT NULL,owner text NOT NULL'),
 ("events",("id","customer_id","note","raw","counter"),("id",),
  "id TEXT NOT NULL PRIMARY KEY,customer_id TEXT NOT NULL REFERENCES customers(id) ON UPDATE CASCADE ON DELETE CASCADE,note TEXT,raw BLOB,counter INTEGER",
  'id text COLLATE "C" PRIMARY KEY,customer_id text NOT NULL REFERENCES customers(id) DEFERRABLE INITIALLY DEFERRED,note text,raw bytea,counter bigint'),
 ("email_outbox",("id","customer_id","status","smtp_message_id","body"),("id",),
  "id TEXT NOT NULL PRIMARY KEY,customer_id TEXT NOT NULL REFERENCES customers(id) ON UPDATE CASCADE ON DELETE CASCADE,status TEXT NOT NULL,smtp_message_id TEXT,body TEXT",
  'id text COLLATE "C" PRIMARY KEY,customer_id text NOT NULL REFERENCES customers(id) DEFERRABLE INITIALLY DEFERRED,status text NOT NULL,smtp_message_id text,body text'),
 ("type_fixture",("k1","k2","raw","amount","note"),("k1","k2"),
  "k1 TEXT NOT NULL,k2 INTEGER NOT NULL,raw BLOB,amount REAL,note TEXT,PRIMARY KEY(k1,k2)",
  'k1 text COLLATE "C" NOT NULL,k2 bigint NOT NULL,raw bytea,amount double precision,note text,PRIMARY KEY(k1,k2)'),
)
LOOKUP={r[0]:r for r in TABLES}
class Drift(RuntimeError):pass
class AckLost(RuntimeError):pass

def ident(x):
    if not x.isidentifier() or not x.isascii():raise ValueError("Invalid identifier")
    return '"'+x+'"'

def pack(*values):
    out=[]
    for x in values:
        if x is None:out.append(["n",None])
        elif type(x) is int:out.append(["i",str(x)])
        elif type(x) is float and math.isfinite(x):out.append(["f",x.hex()])
        elif type(x) is str and "\x00" not in x:out.append(["s",x])
        elif isinstance(x,(bytes,bytearray,memoryview)):out.append(["b",bytes(x).hex()])
        else:raise Drift("Unsupported source value")
    return json.dumps(out,ensure_ascii=False,separators=(",",":"))

def unpack(payload):
    convert={"n":lambda x:None,"i":int,"f":float.fromhex,"s":str,"b":bytes.fromhex}
    result=tuple(convert[k](v) for k,v in json.loads(payload))
    if pack(*result)!=payload:raise Drift("Noncanonical capture record")
    return result

def add_hash(h,item):
    b=item.encode("utf-8")
    h.update(len(b).to_bytes(8,"big"));h.update(b)

def checksum(items):
    h=hashlib.sha256()
    for item in items:add_hash(h,item)
    return h.hexdigest()

def ordered_rows(c,t):
    # Fixed fixture key columns, SQLite BINARY and PG C ordering.
    # Do not accumulate entire row contents in process memory.
    _,cols,pk,*_=LOOKUP[t]
    return c.execute("SELECT "+",".join(map(ident,cols))+" FROM "+ident(t)
        +" ORDER BY "+",".join(map(ident,pk)))

def schema_hash(c):
    return checksum(pack(*r) for r in c.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type,name"))

def fixture_path(root):
    root,_=endpoint(root,ROLE,"fixture-only")
    path=root/"cdc-source.sqlite"
    if path.is_symlink() or (path.exists() and (path.stat().st_uid!=os.getuid() or path.stat().st_nlink!=1)):
        raise RuntimeError("Unsafe fixture file")
    return path

def source_conn(root):
    c=sqlite3.connect(fixture_path(root).as_uri()+"?mode=rw",uri=True,isolation_level=None,timeout=5)
    c.execute("PRAGMA foreign_keys=ON");c.execute("PRAGMA recursive_triggers=ON")
    return c

def setup_source(root):
    path=fixture_path(root)
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600);os.close(fd)
    with closing(source_conn(root)) as c:
        c.execute("PRAGMA journal_mode=WAL");c.execute("BEGIN IMMEDIATE")
        try:
            for t,cols,pk,ddl,_ in TABLES:c.execute(f"CREATE TABLE {ident(t)}({ddl})")
            c.execute("INSERT INTO customers VALUES('base','中文 synthetic','u1'),('delete-me','remove','u2')")
            c.execute("INSERT INTO events VALUES('e1','base',NULL,?,?),('e-delete','delete-me','cascade',NULL,?)",(b"\x00\xff",2**62,-2**62))
            c.execute("INSERT INTO email_outbox VALUES('historic','base','sent','fixture-msg','historic body'),('e-delete','delete-me','draft',NULL,NULL)")
            c.executemany("INSERT INTO type_fixture VALUES(?,?,?,?,?)",[
                ("中文",2**60,b"\x00\x01",0.125,None),("a",0,b"",1.25,""),("z",-1,None,None,"invalid legacy JSON")])
            c.execute("CREATE TABLE cdc_meta(id INTEGER PRIMARY KEY CHECK(id=1),source_id TEXT NOT NULL,schema_digest TEXT NOT NULL)")
            c.execute("CREATE TABLE cdc_batches(seq INTEGER PRIMARY KEY AUTOINCREMENT,created_ns INTEGER NOT NULL,event_count INTEGER,event_hash TEXT)")
            c.execute("CREATE TABLE cdc_events(event_id INTEGER PRIMARY KEY AUTOINCREMENT,seq INTEGER NOT NULL REFERENCES cdc_batches(seq),table_name TEXT NOT NULL,op TEXT NOT NULL,old_row TEXT,new_row TEXT)")
            c.execute("CREATE INDEX cdc_events_seq ON cdc_events(seq,event_id)")
            c.execute("CREATE TABLE cdc_ack(id INTEGER PRIMARY KEY CHECK(id=1),seq INTEGER NOT NULL)")
            c.execute("INSERT INTO cdc_ack VALUES(1,0)")
            for t,cols,*_ in TABLES:
                for action,op in (("INSERT","I"),("UPDATE","U"),("DELETE","D")):
                    old="NULL" if op=="I" else "cdc_pack("+",".join("OLD."+ident(x) for x in cols)+")"
                    new="NULL" if op=="D" else "cdc_pack("+",".join("NEW."+ident(x) for x in cols)+")"
                    c.execute(f"""CREATE TRIGGER {ident("capture_"+t+"_"+op)} AFTER {action} ON {ident(t)}
                    BEGIN INSERT INTO cdc_events(seq,table_name,op,old_row,new_row)
                      VALUES(cdc_txid(),'{t}','{op}',{old},{new}); END""")
            c.execute("INSERT INTO cdc_meta VALUES(1,?,?)",(str(uuid.uuid4()),schema_hash(c)))
            c.commit()
        except BaseException:c.rollback();raise

def check_source(c):
    row=c.execute("SELECT source_id,schema_digest FROM cdc_meta WHERE id=1").fetchone()
    if not row or row[1]!=schema_hash(c):raise Drift("Source schema/capture drift")
    return row[0]

@contextmanager
def business_tx(root):
    """Trusted fixture transaction; capture uses SQLite's single writer lock."""
    with closing(source_conn(root)) as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            check_source(c)
            seq=c.execute("INSERT INTO cdc_batches(created_ns) VALUES(?)",(time.time_ns(),)).lastrowid
            c.create_function("cdc_txid",0,lambda:seq);c.create_function("cdc_pack",-1,pack)
            # Disallow caller transaction control/DDL and direct ledger mutation.
            def authorize(action,a,b,db,trigger):
                if action in (sqlite3.SQLITE_TRANSACTION,sqlite3.SQLITE_ATTACH,sqlite3.SQLITE_DETACH,
                              sqlite3.SQLITE_PRAGMA,sqlite3.SQLITE_DROP_TABLE,sqlite3.SQLITE_ALTER_TABLE,
                              sqlite3.SQLITE_DROP_TRIGGER,sqlite3.SQLITE_CREATE_TABLE,sqlite3.SQLITE_CREATE_TRIGGER):
                    return sqlite3.SQLITE_DENY
                if action in (sqlite3.SQLITE_INSERT,sqlite3.SQLITE_UPDATE,sqlite3.SQLITE_DELETE) and a.startswith("cdc_"):
                    if not(trigger and trigger.startswith("capture_") and a=="cdc_events" and action==sqlite3.SQLITE_INSERT):
                        return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            c.set_authorizer(authorize)
            try:yield c
            finally:c.set_authorizer(None)
            check_source(c)
            rows=c.execute("SELECT table_name,op,old_row,new_row FROM cdc_events WHERE seq=? ORDER BY event_id",(seq,)).fetchall()
            c.execute("UPDATE cdc_batches SET event_count=?,event_hash=? WHERE seq=?",(len(rows),checksum(pack(*r) for r in rows),seq))
            c.commit()
        except BaseException:c.rollback();raise

def setup_target(admin,password):
    from psycopg import sql
    with admin.transaction():
        require_private_admin(admin)
        admin.execute("CREATE SCHEMA p3_cdc")
        admin.execute("SET LOCAL search_path TO p3_cdc,pg_catalog")
        admin.execute(sql.SQL("CREATE ROLE p3_cdc_replica LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}").format(sql.Literal(password)))
        for t,cols,pk,_,ddl in TABLES:admin.execute(f"CREATE TABLE {ident(t)}({ddl})")
        admin.execute("CREATE TABLE replica_state(id integer PRIMARY KEY CHECK(id=1),source_id text NOT NULL,snapshot_seq bigint NOT NULL,applied_seq bigint NOT NULL,snapshot_hash text NOT NULL)")
        admin.execute("CREATE TABLE replica_batches(seq bigint PRIMARY KEY,event_hash text NOT NULL,event_count bigint NOT NULL)")
        admin.execute("REVOKE ALL ON SCHEMA p3_cdc FROM PUBLIC")
        admin.execute("GRANT USAGE ON SCHEMA p3_cdc TO p3_cdc_replica")
        admin.execute("GRANT SELECT,INSERT,UPDATE,DELETE ON "+",".join(ident(t[0]) for t in TABLES)+" TO p3_cdc_replica")
        admin.execute("GRANT SELECT,INSERT ON replica_state,replica_batches TO p3_cdc_replica")
        admin.execute("GRANT UPDATE(applied_seq) ON replica_state TO p3_cdc_replica")

def target_pool(root,pool):
    if not isinstance(pool,RuntimePool) or pool.role!=ROLE or pool.root!=Path(root).resolve():
        raise RuntimeError("Dedicated private replica pool required")
    fixture_path(root)

def state(p,lock=False):
    r=p.execute("SELECT source_id,snapshot_seq,applied_seq,snapshot_hash FROM replica_state WHERE id=1"+(" FOR UPDATE" if lock else "")).fetchone()
    if not r:raise Drift("Target has no initialized snapshot")
    return tuple(r)

def manifest(c):
    result={}
    for t,cols,*_ in TABLES:
        h=hashlib.sha256();count=0
        for r in ordered_rows(c,t):
            add_hash(h,pack(*r));count+=1
        result[t]=(count,h.hexdigest())
    return result

def set_ack(root,source_id,prior,new):
    with closing(source_conn(root)) as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            if check_source(c)!=source_id:raise Drift("Source identity changed")
            if c.execute("UPDATE cdc_ack SET seq=? WHERE id=1 AND seq=? AND ?>=seq AND ?<=(SELECT COALESCE(MAX(seq),0) FROM cdc_batches)",(new,prior,new,new)).rowcount!=1:
                raise Drift("Source acknowledgement conflict")
            c.commit()
        except BaseException:c.rollback();raise

def initialize(root,pool,*,during_snapshot=None):
    """Read snapshot and starting sequence in the same WAL transaction."""
    target_pool(root,pool)
    with closing(source_conn(root)) as s:
        s.execute("PRAGMA query_only=ON");s.execute("BEGIN")
        source_id=check_source(s)
        mark=s.execute("SELECT COALESCE(MAX(seq),0) FROM cdc_batches").fetchone()[0]
        prior=s.execute("SELECT seq FROM cdc_ack WHERE id=1").fetchone()[0]
        if prior!=0:raise Drift("Source already initialized")
        if during_snapshot:during_snapshot()
        with pool.transaction() as p:
            if p.execute("SELECT 1 FROM replica_state").fetchone():raise Drift("Target already initialized")
            result={}
            for t,cols,*_ in TABLES:
                if p.execute("SELECT 1 FROM "+ident(t)+" LIMIT 1").fetchone():raise Drift("Nonempty snapshot target")
                names=",".join(map(ident,cols));h=hashlib.sha256();count=0
                with p.cursor().copy("COPY "+ident(t)+" ("+names+") FROM STDIN") as copy:
                    for r in ordered_rows(s,t):
                        packed=pack(*r);copy.write_row(unpack(packed));add_hash(h,packed);count+=1
                result[t]=(count,h.hexdigest())
            if result!=manifest(p):raise Drift("Initial typed content differs")
            p.execute("INSERT INTO replica_state VALUES(1,%s,%s,%s,%s)",
                (source_id,mark,mark,checksum([json.dumps(result,sort_keys=True)])))
        s.rollback()
    set_ack(root,source_id,prior,mark)
    return mark,result

def batch(c,seq):
    seal=c.execute("SELECT event_count,event_hash FROM cdc_batches WHERE seq=?",(seq,)).fetchone()
    if not seal:raise Drift("Missing source transaction")
    rows=c.execute("SELECT table_name,op,old_row,new_row FROM cdc_events WHERE seq=? ORDER BY event_id",(seq,)).fetchall()
    digest=checksum(pack(*row) for row in rows)
    if tuple(seal)!=(len(rows),digest):raise Drift("Source transaction seal mismatch")
    return rows,digest

def apply_event(p,event):
    t,op,old,new=event
    if t not in LOOKUP or op not in ("I","U","D"):raise Drift("Unknown event contract")
    _,cols,pk,*_=LOOKUP[t]
    old=unpack(old) if old is not None else None;new=unpack(new) if new is not None else None
    if (old is None)!=(op=="I") or (new is None)!=(op=="D"):raise Drift("Invalid event preimage")
    names=",".join(map(ident,cols))
    if op=="I":
        p.execute("INSERT INTO "+ident(t)+" ("+names+") VALUES("+",".join(["%s"]*len(cols))+")",new)
        return
    keys=tuple(old[cols.index(x)] for x in pk)
    where=" AND ".join(ident(x)+"=%s" for x in pk)
    r=p.execute("SELECT "+names+" FROM "+ident(t)+" WHERE "+where+" FOR UPDATE",keys).fetchone()
    if r is None or pack(*r)!=pack(*old):raise Drift("Target preimage mismatch")
    if op=="D":changed=p.execute("DELETE FROM "+ident(t)+" WHERE "+where,keys).rowcount
    else:changed=p.execute("UPDATE "+ident(t)+" SET "+",".join(ident(x)+"=%s" for x in cols)+" WHERE "+where,(*new,*keys)).rowcount
    if changed!=1:raise Drift("Target mutation count mismatch")

def sync_one(root,pool,*,fail_after_event=False,lose_ack=False):
    """One source commit at a time; reconcile target receipt after ACK loss."""
    target_pool(root,pool)
    with closing(source_conn(root)) as s:
        s.execute("PRAGMA query_only=ON");s.execute("BEGIN")
        source_id=check_source(s)
        ack=s.execute("SELECT seq FROM cdc_ack WHERE id=1").fetchone()[0]
        high=s.execute("SELECT COALESCE(MAX(seq),0) FROM cdc_batches").fetchone()[0]
        with pool.transaction() as p:
            sid,snapshot,applied,_=state(p,True)
            if sid!=source_id or not 0<=snapshot<=applied<=high or ack>applied:
                raise Drift("Replication watermarks inconsistent")
            if applied>ack:
                # Initial import ACK loss and competing synchronizers are
                # not automatically recovered in this first prototype.
                if applied!=ack+1 or applied<=snapshot:raise Drift("Ambiguous initial or concurrent acknowledgement")
                events,digest=batch(s,applied)
                stored=p.execute("SELECT event_hash,event_count FROM replica_batches WHERE seq=%s",(applied,)).fetchone()
                if not stored or tuple(stored)!=(digest,len(events)):raise Drift("Target durable receipt differs")
                next_seq=applied
            elif applied==high:return None
            else:
                next_seq=applied+1
                events,digest=batch(s,next_seq)
                for i,event in enumerate(events):
                    apply_event(p,event)
                    if i==0 and fail_after_event:raise AckLost("Synthetic failure before target commit")
                p.execute("INSERT INTO replica_batches VALUES(%s,%s,%s)",(next_seq,digest,len(events)))
                if p.execute("UPDATE replica_state SET applied_seq=%s WHERE id=1 AND applied_seq=%s",(next_seq,applied)).rowcount!=1:
                    raise Drift("Target checkpoint conflict")
        s.rollback()
    if lose_ack:raise AckLost("Synthetic interruption after target commit before source ACK")
    set_ack(root,source_id,ack,next_seq)
    return next_seq

def reconcile(root,pool):
    target_pool(root,pool)
    with closing(source_conn(root)) as s:
        s.execute("PRAGMA query_only=ON");s.execute("BEGIN")
        sid=check_source(s)
        high=s.execute("SELECT COALESCE(MAX(seq),0) FROM cdc_batches").fetchone()[0]
        ack=s.execute("SELECT seq FROM cdc_ack WHERE id=1").fetchone()[0]
        with pool.transaction(read_only=True) as p:
            source,_,applied,_=state(p)
            if (source,applied,ack)!=(sid,high,high):raise Drift("Different reconciliation watermarks")
            left=manifest(s);right=manifest(p)
            if left!=right:raise Drift("Typed table content differs")
            return high,left
