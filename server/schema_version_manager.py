"""Versioned additive SQLite migrations, currently rehearsal-only.

No production apply entrypoint. A baseline attests the observed catalog, not
that historical scripts ran. All schema/ledger changes in a batch share one
explicit transaction; failed/dry runs roll back. No executescript in runner.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import stat
from contextlib import closing

import sqlite_connection_policy as SQLITE

LEDGER="crm_schema_migrations"
LEDGER_DDL="""CREATE TABLE crm_schema_migrations (
 version INTEGER PRIMARY KEY CHECK(version>=0),
 name TEXT NOT NULL,
 checksum TEXT NOT NULL CHECK(length(checksum)=64),
 schema_before TEXT NOT NULL CHECK(length(schema_before)=64),
 schema_after TEXT NOT NULL CHECK(length(schema_after)=64),
 applied_at_utc TEXT NOT NULL
)"""
BASELINE_NAME="observed_baseline_not_historical_execution"
BASELINE_SUM=hashlib.sha256(b"crm-schema-observed-baseline-v1").hexdigest()
IDENT=r"[A-Za-z][A-Za-z0-9_]*"
CREATE=re.compile(r"^CREATE\s+(?:(UNIQUE)\s+)?(TABLE|INDEX)\s+(?:IF\s+NOT\s+EXISTS\s+)?("+IDENT+r")\s*(?=\(|ON\b)",re.I)
# Narrow first release: no constraints requiring existing-row validation,
# no expressions/default functions, no arbitrary DML or destructive down.
ADD=re.compile(r"^ALTER\s+TABLE\s+("+IDENT+r")\s+ADD\s+COLUMN\s+("+IDENT+r")\s+(TEXT|INTEGER|REAL|BLOB|NUMERIC)(?:\s+(?:NOT\s+NULL\s+)?DEFAULT\s+(?:NULL|-?\d+(?:\.\d+)?|'(?:[^']|'')*'))?\s*;?\s*$",re.I)


class MigrationRefused(RuntimeError):
    pass


def digest(value):
    return hashlib.sha256(value).hexdigest()


def json_hash(value):
    return digest(json.dumps(value,separators=(",",":"),ensure_ascii=False).encode())


def catalog(conn,*,include_ledger=False):
    rows=conn.execute("""SELECT type,name,tbl_name,COALESCE(sql,'')
        FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'
        ORDER BY type,name""")
    return [tuple(r) for r in rows if include_ledger or r[1]!=LEDGER]


def fingerprint(conn):
    return json_hash(catalog(conn))


def ledger_present(conn):
    row=conn.execute("SELECT type,sql FROM sqlite_schema WHERE name=?",(LEDGER,)).fetchone()
    if row is None:return False
    if tuple(row)!=("table",LEDGER_DDL):
        raise MigrationRefused("Unexpected migration ledger definition")
    return True


def audit(conn):
    with SQLITE.read_snapshot(conn):
        rows=catalog(conn)
        present=ledger_present(conn)
        history=[dict(zip(("version","name","checksum","schema_before","schema_after","applied_at_utc"),r))
                 for r in conn.execute("SELECT version,name,checksum,schema_before,schema_after,applied_at_utc FROM crm_schema_migrations ORDER BY version")] if present else []
        return {"schema_sha256":json_hash(rows),"objects":{kind:sum(r[0]==kind for r in rows)
                for kind in ("table","index","trigger","view")},
                "sqlite_user_version":conn.execute("PRAGMA user_version").fetchone()[0],
                "ledger_exists":present,"history":history}


@dataclass(frozen=True)
class Migration:
    version:int
    name:str
    sql:bytes

    @property
    def checksum(self):
        return json_hash([self.version,self.name,digest(self.sql)])


def validate_registry(items):
    items=tuple(items)
    if [m.version for m in items]!=list(range(1,len(items)+1)):
        raise MigrationRefused("Registry must be ordered, contiguous and unique")
    if any(not re.fullmatch(r"[a-z0-9_]{1,100}",m.name) for m in items):
        raise MigrationRefused("Invalid migration name")
    if len({m.name for m in items})!=len(items):
        raise MigrationRefused("Duplicate migration name")
    return items


def statements(data):
    if len(data)>1024*1024:raise MigrationRefused("Migration file too large")
    text=data.decode("utf-8")
    chunk=""
    for ch in text:
        chunk+=ch
        if ch==";" and sqlite3.complete_statement(chunk):
            sql=re.sub(r"\A(?:\s*--[^\n]*(?:\n|$))*\s*","",chunk).strip()
            if sql:yield sql
            chunk=""
    if re.sub(r"(?m)^\s*--[^\n]*$","",chunk).strip():
        raise MigrationRefused("Incomplete SQL statement")


def _history(conn,items):
    if not ledger_present(conn):return []
    history=[tuple(r) for r in conn.execute(
        "SELECT version,name,checksum,schema_before,schema_after FROM crm_schema_migrations ORDER BY version")]
    if not history:raise MigrationRefused("Ledger has no baseline")
    base=history[0]
    if base[:3]!=(0,BASELINE_NAME,BASELINE_SUM) or base[3]!=base[4]:
        raise MigrationRefused("Baseline record invalid")
    if len(history)>len(items)+1:raise MigrationRefused("Database ahead of registry")
    for index,r in enumerate(history[1:],1):
        m=items[index-1]
        if r[:3]!=(m.version,m.name,m.checksum):
            raise MigrationRefused("Migration history/checksum mismatch")
        if r[3]!=history[index-1][4]:
            raise MigrationRefused("Migration schema hash chain broken")
    if history[-1][4]!=fingerprint(conn):
        raise MigrationRefused("Untracked schema drift")
    return history


def plan(conn,registry):
    items=validate_registry(registry)
    with SQLITE.read_snapshot(conn):
        history=_history(conn,items)
        current=history[-1][0] if history else -1
        value={"schema_sha256":fingerprint(conn),"ledger_exists":bool(history),
               "current_version":current,
               "registry":[[m.version,m.name,m.checksum] for m in items],
               "pending":[m.version for m in items if m.version>current]}
        return {**value,"plan_sha256":json_hash(value)}


def _name_safe(name):
    if name.lower().startswith("sqlite_") or name.lower()==LEDGER:
        raise MigrationRefused("Reserved schema object")


def _exec_additive(conn,sql):
    create=CREATE.match(sql)
    add=ADD.fullmatch(sql)
    if not create and not add:
        raise MigrationRefused("Only additive CREATE TABLE/INDEX and simple ADD COLUMN allowed")
    if add:
        table,col=add.group(1,2);_name_safe(table)
        if not conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=? COLLATE NOCASE",(table,)).fetchone():
            raise MigrationRefused("ADD COLUMN table absent")
        if col.lower() in {r[1].lower() for r in conn.execute("PRAGMA table_xinfo("+table+")")}:
            raise MigrationRefused("Untracked pre-existing column; do not silently adopt")
        conn.execute(sql)
        return
    kind,name=create.group(2,3);_name_safe(name)
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE name=? COLLATE NOCASE",(name,)).fetchone():
        raise MigrationRefused("Untracked pre-existing object; do not silently adopt")
    # SQLite authorizer sees engine-generated catalog writes as well as
    # application SQL. Allow catalog maintenance only, deny SELECT/ATTACH/
    # transaction statements and application data writes (incl. CTAS).
    catalog_names={"sqlite_master","sqlite_schema"}
    allowed={sqlite3.SQLITE_CREATE_TABLE,sqlite3.SQLITE_CREATE_INDEX,
             sqlite3.SQLITE_REINDEX}
    def auth(action,a,b,db,trigger):
        if trigger or db not in (None,"main"):return sqlite3.SQLITE_DENY
        if action in allowed:
            if a and a.lower()==LEDGER:return sqlite3.SQLITE_DENY
            if action==sqlite3.SQLITE_CREATE_INDEX and b and b.lower()==LEDGER:return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        if action in (sqlite3.SQLITE_INSERT,sqlite3.SQLITE_UPDATE,sqlite3.SQLITE_DELETE):
            return sqlite3.SQLITE_OK if a in catalog_names else sqlite3.SQLITE_DENY
        if action==sqlite3.SQLITE_READ:
            return sqlite3.SQLITE_DENY if a and a.lower()==LEDGER else sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    conn.set_authorizer(auth)
    try:conn.execute(sql)
    finally:conn.set_authorizer(None)
    actual=conn.execute("SELECT type FROM sqlite_schema WHERE name=?",(name,)).fetchone()
    if not actual or actual[0]!=kind.lower():
        raise MigrationRefused("Migration did not create intended object")


def _sandbox(path):
    p=Path(path)
    if (os.environ.get("CRM_TEST_MODE")!="1" or p.is_symlink() or not p.is_file()
            or p.parent.is_symlink() or not p.parent.name.startswith("crm-schema-rehearsal-")
            or p.parent.resolve().parent!=Path(tempfile.gettempdir()).resolve()):
        raise MigrationRefused("Apply is rehearsal-only; production migration is not enabled")
    folder=p.parent.stat();file=p.stat()
    if (folder.st_uid!=os.getuid() or stat.S_IMODE(folder.st_mode)&0o077
            or file.st_uid!=os.getuid() or file.st_nlink!=1):
        raise MigrationRefused("Non-private or shared database refused")
    return p.resolve()


def apply_rehearsal(path,registry,*,expected_plan_sha256,dry_run=False):
    path=_sandbox(path)
    items=validate_registry(registry)
    with closing(SQLITE.open_connection(path,mode="rw",timeout=5,foreign_keys=True)) as c:
        SQLITE.begin_write(c)
        try:
            preview=plan(c,items)
            if preview["plan_sha256"]!=expected_plan_sha256:
                raise MigrationRefused("Plan changed since review")
            if c.execute("PRAGMA foreign_keys").fetchone()[0]!=1:
                raise MigrationRefused("Foreign key enforcement disabled")
            if c.execute("PRAGMA foreign_key_check").fetchone():
                raise MigrationRefused("Baseline foreign key violations")
            stamp=datetime.now(timezone.utc).isoformat(timespec="seconds")
            def record(version,name,checksum,before,after):
                c.execute("INSERT INTO crm_schema_migrations VALUES(?,?,?,?,?,?)",
                          (version,name,checksum,before,after,stamp))
            if not preview["ledger_exists"]:
                before=fingerprint(c)
                c.execute(LEDGER_DDL)
                record(0,BASELINE_NAME,BASELINE_SUM,before,before)
            applied=[]
            for m in items:
                if m.version not in preview["pending"]:continue
                before=fingerprint(c)
                count=0
                for stmt in statements(m.sql):
                    _exec_additive(c,stmt);count+=1
                after=fingerprint(c)
                if not count or after==before:
                    raise MigrationRefused("Empty or no-op migration")
                record(m.version,m.name,m.checksum,before,after)
                applied.append(m.version)
            if c.execute("PRAGMA quick_check").fetchall()!=[("ok",)]:
                raise MigrationRefused("Integrity validation failed")
            if c.execute("PRAGMA foreign_key_check").fetchone():
                raise MigrationRefused("Post-migration foreign key violations")
            _history(c,items)
            result={"applied_versions":applied,"baseline_created":not preview["ledger_exists"],
                    "schema_sha256":fingerprint(c),"dry_run":bool(dry_run)}
            if dry_run:c.rollback()
            else:c.commit()
            return result
        except BaseException:
            c.rollback()
            raise


def _registry_document():
    root=Path(__file__).resolve().parent/"migrations"
    raw=json.loads((root/"versioned_registry.json").read_text(encoding="utf-8"))
    if raw.get("format_version")!=1:raise MigrationRefused("Unknown registry format")
    return root,raw


def _load_files(root,entries):
    items=[]
    for entry in entries:
        filename=entry["file"]
        if not re.fullmatch(r"[A-Za-z0-9_]+\.sql",filename):
            raise MigrationRefused("Invalid registry migration filename")
        path=root/filename
        if path.is_symlink() or not path.is_file():
            raise MigrationRefused("Migration file unavailable")
        sql=path.read_bytes()
        if digest(sql)!=entry["sha256"]:
            raise MigrationRefused("Registry file checksum mismatch")
        items.append(Migration(entry["version"],entry["name"],sql))
    return validate_registry(items)


def rehearsal_registry():
    # Historical files replayed only on isolated pre-engagement fixtures.
    # They are NOT pending production migrations or retroactive ledger rows.
    root,raw=_registry_document()
    return _load_files(root,raw["legacy_replay_files"])


def production_registry():
    root,raw=_registry_document()
    return _load_files(root,raw["production_migrations"])


def production_review(conn):
    """Read-only review, not authorization to adopt or execute a migration."""
    _,raw=_registry_document()
    baseline=raw["production_baseline_review"]
    with SQLITE.read_snapshot(conn):
        report=audit(conn)
        current=plan(conn,production_registry())
        return {"observed_baseline":baseline,
                "matches_reviewed_baseline":report["schema_sha256"]==baseline["schema_sha256"] and
                    report["objects"]==baseline["objects"] and
                    report["sqlite_user_version"]==baseline["sqlite_user_version"],
                "plan":current,"production_apply_enabled":False}
