"""V3 signed-request replay fence for the isolated approval service.

A gateway assertion may be used once, even if the subsequent business
transaction is rejected or its outcome is unknown. No production installer.
"""
from postgres_p3_approval_schema import require_private_admin,digest
from postgres_p3_permissions import definer
import postgres_p3_approval_authorization as V2

VERSION=3
NAME="signed-approval-replay-fence"
DDL="""CREATE TABLE approval_signed_requests(
 fingerprint text PRIMARY KEY CHECK(fingerprint ~ '^[a-f0-9]{64}$'),
 signed_epoch bigint NOT NULL,
 accepted_at timestamptz NOT NULL DEFAULT clock_timestamp())"""
GRANT="GRANT INSERT,SELECT ON approval_signed_requests TO p3_approval_guard"
ARGS="fingerprint_arg text,epoch_arg bigint,actor_arg text,email_arg text,digest_arg text"
BODY="""BEGIN
 IF session_user <> 'p3_approval_authorizer' OR fingerprint_arg IS NULL
 OR fingerprint_arg !~ '^[a-f0-9]{64}$' OR epoch_arg IS NULL
 OR abs(floor(extract(epoch from clock_timestamp()))::bigint-epoch_arg)>45 THEN
   RAISE EXCEPTION 'invalid or expired signed approval' USING ERRCODE='42501';
 END IF;
 INSERT INTO approval_signed_requests(fingerprint,signed_epoch)
 VALUES(fingerprint_arg,epoch_arg) ON CONFLICT(fingerprint) DO NOTHING;
 IF NOT FOUND THEN RETURN NULL; END IF;
 RETURN issue_human_approval(actor_arg,email_arg,digest_arg);
END"""
def source_digest():
    return digest([VERSION,NAME,DDL,GRANT,ARGS,BODY])
PIN="cd87c91f72e3068364ec713c1770531f337b5ca2f72fdedb4cfdf6d191501c21"

def catalog(c):
    parent=c.execute("SELECT name,source_sha256,catalog_sha256 FROM approval_schema_versions WHERE version=2").fetchone()
    if not parent or tuple(parent)!=(V2.NAME,V2.PIN,V2.catalog(c)):
        raise RuntimeError("Approval V2 structure mismatch")
    fn=c.execute("""SELECT pg_get_functiondef(p.oid),p.proacl::text,
      pg_get_userbyid(p.proowner),p.prosecdef FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
      WHERE n.nspname='p3_evidence' AND p.proname='issue_signed_human_approval'""").fetchall()
    if len(fn)!=1 or not fn[0][3] or fn[0][2]!="p3_approval_guard":
        raise RuntimeError("Missing replay guard")
    cols=c.execute("""SELECT a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,a.attacl::text,
       pg_get_expr(d.adbin,d.adrelid) FROM pg_attribute a
       LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
       WHERE a.attrelid='p3_evidence.approval_signed_requests'::regclass
       AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum""").fetchall()
    checks=c.execute("""SELECT conname,pg_get_constraintdef(oid),convalidated FROM pg_constraint
       WHERE conrelid='p3_evidence.approval_signed_requests'::regclass ORDER BY conname""").fetchall()
    acl=c.execute("SELECT relacl::text,pg_get_userbyid(relowner) FROM pg_class WHERE oid='p3_evidence.approval_signed_requests'::regclass").fetchall()
    for role in ("p3_approval_writer","p3_approval_authorizer"):
        for priv in ("SELECT","INSERT","UPDATE","DELETE","TRUNCATE"):
            if c.execute("SELECT has_table_privilege(%s,'p3_evidence.approval_signed_requests',%s)",(role,priv)).fetchone()[0]:
                raise RuntimeError("Replay ledger exposed")
    return digest([tuple(parent),*[[tuple(r) for r in rows] for rows in (fn,cols,checks,acl)]])

def install(c):
    require_private_admin(c)
    if source_digest()!=PIN:raise RuntimeError("Replay schema source drift")
    existing=c.execute("SELECT name,source_sha256,catalog_sha256 FROM approval_schema_versions WHERE version=3").fetchone()
    if existing:
        if tuple(existing)!=(NAME,PIN,catalog(c)):raise RuntimeError("Replay schema drift")
        return False
    assert not V2.install(c)
    c.execute(DDL)
    c.execute(GRANT)
    definer(c,"p3_evidence","issue_signed_human_approval",ARGS,"uuid",BODY,
        "p3_approval_guard",("p3_approval_authorizer",))
    c.execute("INSERT INTO approval_schema_versions(version,name,source_sha256,catalog_sha256) VALUES(%s,%s,%s,%s)",
        (VERSION,NAME,PIN,catalog(c)))
    return True
