"""Versioned approval prerequisites for the private PG rehearsal only."""
import hashlib
import json
import os
from pathlib import Path

from approval_evidence_repository import TABLES
from postgres_p3_permissions import definer
from postgres_rehearsal_adapter import require_transaction
from multi_sales_personal_immediate_m700 import SCHEMA as IMMEDIATE

SCHEMA="p3_evidence"
VERSION=1
NAME="approval-intent-and-evidence-fence"
GUARDED=tuple(sorted(TABLES|{"email_signature_settings","crm_users","user_channel_bindings",
    "crm_user_preferences","mailbox_transport_profiles","email_account_signatures",
    "personal_email_handoff_intents","personal_email_immediate_intents",
    "personal_email_attachment_receipts","personal_email_attachment_receipt_history"}))
LOCK="BEGIN PERFORM id FROM approval_runtime WHERE id=1 FOR UPDATE; IF NOT FOUND THEN RAISE EXCEPTION 'missing approval fence'; END IF; END"
SERIALIZE="BEGIN PERFORM lock_approval_evidence(); RETURN NULL; END"
RUNTIME="CREATE TABLE approval_runtime(id integer PRIMARY KEY CHECK(id=1))"
TRIGGER="CREATE TRIGGER approval_evidence_fence BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON {} FOR EACH STATEMENT EXECUTE FUNCTION serialize_approval_evidence()"
GRANTS=("GRANT SELECT,UPDATE ON approval_runtime TO p3_approval_guard",
    "GRANT SELECT(email_id) ON personal_email_immediate_intents TO p3_approval_writer")
LEDGER="""CREATE TABLE approval_schema_versions(
 version integer PRIMARY KEY,name text NOT NULL,source_sha256 text NOT NULL,
 catalog_sha256 text NOT NULL,installed_at timestamptz NOT NULL DEFAULT statement_timestamp())"""
def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":")).encode()).hexdigest()
def source_digest():
    return digest([VERSION,NAME,IMMEDIATE,RUNTIME,LOCK,SERIALIZE,TRIGGER,LEDGER,GUARDED,GRANTS,
                   "p3_approval_guard","p3_approval_writer"])
PIN="ea701438c04fc15b863e629031582f54223e8eb8093c9696b4444f6deed2d8fa"

def require_private_admin(c):
    require_transaction(c)
    db,user,session,directory,tcp=c.execute("""SELECT current_database(),current_user,session_user,
        current_setting('data_directory'),inet_server_addr()""").fetchone()
    root=Path(directory).parent.resolve()
    if (os.getenv("CRM_TEST_MODE")!="1" or (db,user,session,tcp)!=("postgres","crm_rehearsal","crm_rehearsal",None)
        or root.parent!=Path("/tmp").resolve() or not root.name.startswith("crm-pg-rehearsal-")
        or root.stat().st_uid!=os.getuid() or root.stat().st_mode & 0o077
        or not (root/"REHEARSAL_ONLY").is_file()
        or any((root/n).is_symlink() for n in ("REHEARSAL_ONLY","socket","data"))):
        raise RuntimeError("Only private rehearsal schema may be migrated")
    c.execute("SET LOCAL search_path TO p3_evidence,pg_catalog")

def exists(c,name):
    return c.execute("SELECT to_regclass(%s) IS NOT NULL",(SCHEMA+"."+name,)).fetchone()[0]

def catalog(c):
    # Normalized catalog evidence includes data types/defaults, checks, indexes,
    # function bodies, ACLs and all enabled statement-level fence triggers.
    objects=("approval_runtime","personal_email_immediate_intents","approval_schema_versions")
    cols=c.execute("""SELECT table_name,column_name,ordinal_position,data_type,is_nullable,column_default
        FROM information_schema.columns WHERE table_schema=%s AND table_name=ANY(%s)
        ORDER BY table_name,ordinal_position""",(SCHEMA,list(objects))).fetchall()
    constraints=c.execute("""SELECT r.relname,k.conname,pg_get_constraintdef(k.oid),k.convalidated
        FROM pg_constraint k JOIN pg_class r ON r.oid=k.conrelid JOIN pg_namespace n ON n.oid=r.relnamespace
        WHERE n.nspname=%s AND r.relname=ANY(%s) ORDER BY r.relname,k.conname""",(SCHEMA,list(objects))).fetchall()
    functions=c.execute("""SELECT p.proname,pg_get_functiondef(p.oid),p.prosecdef,
        pg_get_userbyid(p.proowner),p.proacl::text
        FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname=%s AND p.proname IN ('lock_approval_evidence','serialize_approval_evidence')
        ORDER BY p.proname""",(SCHEMA,)).fetchall()
    triggers=c.execute("""SELECT r.relname,t.tgenabled,pg_get_triggerdef(t.oid)
        FROM pg_trigger t JOIN pg_class r ON r.oid=t.tgrelid JOIN pg_namespace n ON n.oid=r.relnamespace
        WHERE n.nspname=%s AND t.tgname='approval_evidence_fence' ORDER BY r.relname""",(SCHEMA,)).fetchall()
    indexes=c.execute("""SELECT tablename,indexname,indexdef FROM pg_indexes
        WHERE schemaname=%s AND tablename=ANY(%s) ORDER BY tablename,indexname""",(SCHEMA,list(objects))).fetchall()
    acl=c.execute("""SELECT r.relname,pg_get_userbyid(r.relowner),r.relacl::text FROM pg_class r JOIN pg_namespace n ON n.oid=r.relnamespace
        WHERE n.nspname=%s AND r.relname=ANY(%s) ORDER BY r.relname""",(SCHEMA,list(objects))).fetchall()
    column_acl=c.execute("""SELECT r.relname,a.attname,a.attacl::text FROM pg_attribute a
        JOIN pg_class r ON r.oid=a.attrelid JOIN pg_namespace n ON n.oid=r.relnamespace
        WHERE n.nspname=%s AND r.relname=ANY(%s) AND a.attnum>0 AND NOT a.attisdropped
        ORDER BY r.relname,a.attnum""",(SCHEMA,list(objects))).fetchall()
    if {r[0] for r in cols}!=set(objects) or len(functions)!=2 or tuple(r[0] for r in triggers)!=GUARDED:
        raise RuntimeError("Incomplete approval schema")
    if any(r[1]!="O" for r in triggers) or any(not r[2] or r[3]!="p3_approval_guard" for r in functions):
        raise RuntimeError("Approval fence disabled or untrusted")
    if [tuple(r) for r in c.execute("SELECT id FROM approval_runtime").fetchall()]!=[(1,)]:
        raise RuntimeError("Approval singleton missing")
    return digest([[tuple(r) for r in rows] for rows in (cols,constraints,functions,triggers,indexes,acl,column_acl)])

def install(c):
    """Caller owns the transaction; no implicit commit, repair, or production path."""
    from psycopg import sql
    require_private_admin(c)
    if source_digest()!=PIN:raise RuntimeError("Approval migration source drift")
    if exists(c,"approval_schema_versions"):
        rows=c.execute("SELECT version,name,source_sha256,catalog_sha256 FROM approval_schema_versions ORDER BY version").fetchall()
        if len(rows)!=1 or tuple(rows[0])!=(VERSION,NAME,PIN,catalog(c)):
            raise RuntimeError("Approval migration ledger/catalog mismatch")
        return False
    if exists(c,"approval_runtime"):raise RuntimeError("Unversioned approval fence")
    # Immediate intent table is absent from the current production catalogue;
    # refuse an unversioned pre-existing table rather than bless its shape.
    if exists(c,"personal_email_immediate_intents"):raise RuntimeError("Unversioned immediate intent table")
    c.execute(IMMEDIATE)
    c.execute(RUNTIME)
    c.execute("INSERT INTO approval_runtime VALUES(1)")
    c.execute(GRANTS[0])
    definer(c,SCHEMA,"lock_approval_evidence","","void",LOCK,"p3_approval_guard",("p3_approval_writer",))
    definer(c,SCHEMA,"serialize_approval_evidence","","trigger",SERIALIZE,"p3_approval_guard",())
    for table in GUARDED:
        c.execute(sql.SQL(TRIGGER).format(sql.Identifier(table)))
    c.execute(LEDGER)
    # The existing rehearsal grants this column later; install it here so the
    # verified schema already has its final ACL.
    c.execute(GRANTS[1])
    c.execute("INSERT INTO approval_schema_versions(version,name,source_sha256,catalog_sha256) VALUES(%s,%s,%s,%s)",
              (VERSION,NAME,PIN,catalog(c)))
    return True
