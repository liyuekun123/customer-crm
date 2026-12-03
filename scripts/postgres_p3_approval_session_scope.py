"""V7 private rehearsal: retire legacy issuer and bind tickets to sessions."""
from postgres_p3_approval_schema import require_private_admin,digest
from postgres_p3_permissions import definer
import postgres_p3_approval_receipt_scope as V6

VERSION=7
NAME="approval-session-bound-issuer"
DDL="""CREATE TABLE approval_ticket_sessions(
 token_hash text PRIMARY KEY CHECK(token_hash ~ '^[a-f0-9]{64}$'),
 actor text NOT NULL, session_version bigint NOT NULL CHECK(session_version>=0),
 fingerprint text NOT NULL UNIQUE REFERENCES approval_signed_requests(fingerprint))"""
ISSUE="""DECLARE result uuid;
BEGIN
 IF session_user<>'p3_session_authorizer' OR fingerprint_arg IS NULL OR fingerprint_arg !~ '^[a-f0-9]{64}$'
 OR epoch_arg IS NULL OR abs(floor(extract(epoch from clock_timestamp()))::bigint-epoch_arg)>45
 OR actor_arg IS NULL OR email_arg IS NULL OR digest_arg IS NULL OR digest_arg !~ '^[a-f0-9]{64}$'
 OR version_arg IS NULL OR version_arg<0 THEN
   RAISE EXCEPTION 'invalid signed approval session' USING ERRCODE='42501'; END IF;
 INSERT INTO approval_signed_requests(fingerprint,signed_epoch)
 VALUES(fingerprint_arg,epoch_arg) ON CONFLICT(fingerprint) DO NOTHING;
 IF NOT FOUND THEN RETURN NULL; END IF;
 INSERT INTO approval_request_authorizations(actor,email_id,expected_digest,expires_at)
 VALUES(actor_arg,email_arg,digest_arg,clock_timestamp()+interval '45 seconds') RETURNING token INTO result;
 INSERT INTO approval_ticket_sessions(token_hash,actor,session_version,fingerprint)
 VALUES(encode(sha256(convert_to(result::text,'UTF8')),'hex'),actor_arg,version_arg,fingerprint_arg);
 RETURN result;
END"""
CHECK="""BEGIN
 IF TG_OP='INSERT' THEN
   IF session_user='p3_approval_authorizer' THEN
     RAISE EXCEPTION 'retired approval issuer' USING ERRCODE='42501'; END IF;
   RETURN NEW;
 END IF;
 IF session_user='p3_approval_writer' THEN
   PERFORM lock_approval_evidence();
   IF NOT EXISTS(SELECT 1 FROM approval_ticket_sessions s JOIN crm_users u ON u.id=s.actor
     WHERE s.token_hash=encode(sha256(convert_to(NEW.token::text,'UTF8')),'hex')
     AND s.actor=NEW.actor AND u.status='active' AND u.role IN ('admin','sales')
     AND u.session_version=s.session_version) THEN
     RAISE EXCEPTION 'approval session revoked' USING ERRCODE='42501'; END IF;
 END IF;
 RETURN NEW;
END"""
FUNCS=(
 ("issue_session_human_approval","fingerprint_arg text,epoch_arg bigint,actor_arg text,email_arg text,digest_arg text,version_arg bigint","uuid",ISSUE,("p3_session_authorizer",)),
 ("enforce_approval_ticket_session","","trigger",CHECK,()),
)
GRANTS=(
 "ALTER ROLE p3_approval_authorizer NOLOGIN",
 "GRANT USAGE ON SCHEMA p3_evidence TO p3_session_authorizer",
 "GRANT SELECT(session_version) ON crm_users TO p3_approval_guard",
 "GRANT SELECT,INSERT ON approval_ticket_sessions TO p3_approval_guard",
)
TRIGGER="CREATE TRIGGER approval_ticket_session_guard BEFORE INSERT OR UPDATE ON approval_request_authorizations FOR EACH ROW EXECUTE FUNCTION enforce_approval_ticket_session()"

def catalog(c):
    roles=c.execute("""SELECT rolname,rolcanlogin,rolsuper,rolcreaterole,rolcreatedb,rolinherit,rolbypassrls
       FROM pg_roles WHERE rolname IN ('p3_approval_authorizer','p3_session_authorizer') ORDER BY rolname""").fetchall()
    if [tuple(r) for r in roles]!=[("p3_approval_authorizer",False,False,False,False,False,False),
                                  ("p3_session_authorizer",True,False,False,False,False,False)]:
        raise RuntimeError("Approval issuer role drift")
    if c.execute("""SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid IN (m.roleid,m.member)
       WHERE r.rolname IN ('p3_approval_authorizer','p3_session_authorizer')""").fetchone():
        raise RuntimeError("Approval issuer membership drift")
    for role in ("p3_approval_writer","p3_session_authorizer","p3_approval_authorizer","p3_identity_reader","p3_evidence_reader"):
        for table in ("approval_ticket_sessions","approval_request_authorizations","approval_signed_requests"):
            if c.execute("SELECT has_any_column_privilege(%s,%s,'SELECT,INSERT,UPDATE,REFERENCES') OR has_table_privilege(%s,%s,'DELETE,TRUNCATE')",
                 (role,"p3_evidence."+table,role,"p3_evidence."+table)).fetchone()[0]:
                raise RuntimeError("Approval session ledger exposed")
    for fn in ("issue_human_approval(text,text,text)","issue_signed_human_approval(text,bigint,text,text,text)"):
        if c.execute("SELECT has_function_privilege('p3_session_authorizer',%s,'EXECUTE')",("p3_evidence."+fn,)).fetchone()[0]:
            raise RuntimeError("New issuer can call legacy entry")
    f=c.execute("""SELECT p.proname,pg_get_functiondef(p.oid),p.proacl::text,pg_get_userbyid(p.proowner),p.prosecdef
       FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='p3_evidence'
       AND p.proname=ANY(%s) ORDER BY p.proname""",([x[0] for x in FUNCS],)).fetchall()
    t=c.execute("""SELECT tgenabled,pg_get_triggerdef(oid) FROM pg_trigger
       WHERE tgrelid='p3_evidence.approval_request_authorizations'::regclass AND tgname='approval_ticket_session_guard'""").fetchall()
    if len(f)!=len(FUNCS) or any(r[3]!="p3_approval_guard" or not r[4] for r in f) or len(t)!=1 or t[0][0]!="O":
        raise RuntimeError("Approval session guard drift")
    cols=c.execute("""SELECT attname,format_type(atttypid,atttypmod),attnotnull,attacl::text FROM pg_attribute
        WHERE attrelid='p3_evidence.approval_ticket_sessions'::regclass AND attnum>0 AND NOT attisdropped ORDER BY attnum""").fetchall()
    constraints=c.execute("""SELECT conname,pg_get_constraintdef(oid),convalidated FROM pg_constraint
        WHERE conrelid='p3_evidence.approval_ticket_sessions'::regclass ORDER BY conname""").fetchall()
    return digest([[tuple(r) for r in rows] for rows in (roles,f,t,cols,constraints)])

def install(c):
    require_private_admin(c)
    if V6.install(c):raise RuntimeError("V6 must already exist")
    source=digest([VERSION,NAME,DDL,FUNCS,GRANTS,TRIGGER])
    row=c.execute("SELECT name,source_sha256,catalog_sha256 FROM approval_schema_versions WHERE version=7").fetchone()
    if row:
        if tuple(row)!=(NAME,source,catalog(c)):raise RuntimeError("Approval session scope drift")
        return False
    c.execute(DDL)
    for statement in GRANTS:c.execute(statement)
    for name,args,returns,body,roles in FUNCS:
        definer(c,"p3_evidence",name,args,returns,body,"p3_approval_guard",roles)
    c.execute(TRIGGER)
    c.execute("INSERT INTO approval_schema_versions(version,name,source_sha256,catalog_sha256) VALUES(%s,%s,%s,%s)",(VERSION,NAME,source,catalog(c)))
    return True
