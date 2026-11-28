"""Private rehearsal: independent authorization and guarded approval CAS.

This protects the human approval transition against an internal SQL caller
without a matching ticket. It does not independently evaluate the Python
business gates. No production migration or credential lookup.
"""
import postgres_p3_approval_schema as V1
from postgres_p3_approval_schema import require_private_admin,digest
from postgres_p3_permissions import definer

VERSION=2
NAME="one-time-human-approval-authorization"
SCHEMA="p3_evidence"
FIELDS="status,approval_status,approved_at,approved_by_user_id,approved_by,approved_content_hash,content_hash,sender_identity_hash,signature_snapshot_hash"
DDL="""CREATE TABLE approval_request_authorizations(
 token uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 actor text NOT NULL,email_id text NOT NULL,expected_digest text NOT NULL,
 expires_at timestamptz NOT NULL,bound_xid bigint,consumed_at timestamptz,rebound_digest text,
 CHECK(expected_digest ~ '^[a-f0-9]{64}$'), CHECK(rebound_digest IS NULL OR rebound_digest ~ '^[a-f0-9]{64}$'))"""
ISSUE="""DECLARE result uuid;
BEGIN
 IF session_user <> 'p3_approval_authorizer' OR actor_arg IS NULL OR email_arg IS NULL
    OR digest_arg IS NULL OR digest_arg !~ '^[a-f0-9]{64}$' THEN
    RAISE EXCEPTION 'invalid approval authorization' USING ERRCODE='42501';
 END IF;
 INSERT INTO approval_request_authorizations(actor,email_id,expected_digest,expires_at)
 VALUES(actor_arg,email_arg,digest_arg,clock_timestamp()+interval '45 seconds') RETURNING token INTO result;
 RETURN result;
END"""
BIND="""BEGIN
 IF session_user <> 'p3_approval_writer' THEN
   RAISE EXCEPTION 'invalid approval role' USING ERRCODE='42501';
 END IF;
 PERFORM lock_approval_evidence();
 UPDATE approval_request_authorizations SET bound_xid=txid_current()
 WHERE token=token_arg AND actor=actor_arg AND email_id=email_arg
 AND expected_digest=digest_arg AND expires_at>clock_timestamp()
 AND consumed_at IS NULL AND bound_xid IS NULL;
 IF NOT FOUND THEN RETURN false; END IF;
 IF NOT EXISTS(SELECT 1 FROM email_outbox WHERE id=email_arg
   AND sales_owner_user_id=actor_arg AND content_hash=digest_arg) THEN
   RAISE EXCEPTION 'approval authorization no longer matches draft' USING ERRCODE='42501';
 END IF;
 RETURN true;
END"""
REBIND="""BEGIN
 IF session_user <> 'p3_approval_writer' THEN
   RAISE EXCEPTION 'invalid approval role' USING ERRCODE='42501';
 END IF;
 PERFORM lock_approval_evidence();
 IF actor_arg IS DISTINCT FROM 'usr_alex' OR account_arg IS DISTINCT FROM 'mail_alex_lanjing'
 OR sender_arg IS NULL OR signature_arg IS NULL OR new_arg IS NULL
 OR sender_arg !~ '^[a-f0-9]{64}$' OR signature_arg !~ '^[a-f0-9]{64}$' OR new_arg !~ '^[a-f0-9]{64}$'
 OR NOT EXISTS(SELECT 1 FROM approval_request_authorizations
 WHERE token=token_arg AND actor=actor_arg AND email_id=email_arg
 AND expected_digest=old_arg AND bound_xid=txid_current() AND consumed_at IS NULL
 AND rebound_digest IS NULL AND expires_at>clock_timestamp()) THEN RETURN false; END IF;
 UPDATE email_outbox SET sender_identity_hash=sender_arg,signature_snapshot_hash=signature_arg,
 content_hash=new_arg,updated_at=stamp_arg
 WHERE id=email_arg AND mailbox_account_id=account_arg AND sales_owner_user_id=actor_arg
 AND content_hash=old_arg AND status IN ('draft','awaiting_approval') AND approval_status<>'approved'
 AND sender_identity_hash IS NULL AND signature_snapshot_hash IS NULL
 AND approved_content_hash IS NULL AND approved_at IS NULL AND scheduled_at IS NULL
 AND email_mcp_msgid IS NULL AND smtp_message_id IS NULL AND sent_at IS NULL
 AND review_held_at IS NULL AND crm_event_id IS NULL AND transport_job_account_id IS NULL
 AND reply_to_inbound_id IS NULL
 AND ai_metadata_json::jsonb #>> '{step6_migrated_legacy,old_queue_status}'='cancelled'
 AND ai_metadata_json::jsonb #>> '{step6_migrated_legacy,original_send_at_beijing}'=send_at_beijing
 AND COALESCE(ai_metadata_json::jsonb #>> '{step6_migrated_legacy,approved_content_hash}','') ~ '^[a-f0-9]{64}$'
 AND COALESCE(ai_metadata_json::jsonb #>> '{step6_migrated_legacy,original_mail_msgid}','')<>'';
 IF NOT FOUND THEN RETURN false; END IF;
 UPDATE approval_request_authorizations SET rebound_digest=new_arg WHERE token=token_arg;
 RETURN true;
END"""
APPLY="""BEGIN
 IF session_user <> 'p3_approval_writer' THEN
   RAISE EXCEPTION 'invalid approval role' USING ERRCODE='42501';
 END IF;
 PERFORM lock_approval_evidence();
 IF NOT EXISTS(SELECT 1 FROM approval_request_authorizations
  WHERE token=token_arg AND actor=actor_arg AND email_id=email_arg
  AND bound_xid=txid_current() AND consumed_at IS NULL AND expires_at>clock_timestamp()
  AND COALESCE(rebound_digest,expected_digest)=digest_arg) THEN
   RETURN false;
 END IF;
 UPDATE email_outbox e SET status='approved',approval_status='approved',
 approved_at=stamp_arg,approved_by_user_id=actor_arg,approved_by=actor_arg,
 approved_content_hash=digest_arg,updated_at=stamp_arg
 WHERE e.id=email_arg AND e.sales_owner_user_id=actor_arg AND e.mailbox_account_id=account_arg
 AND e.status IN ('draft','awaiting_approval') AND e.approval_status<>'approved'
 AND e.approved_at IS NULL AND e.approved_content_hash IS NULL AND e.content_hash=digest_arg
 AND e.review_held_at IS NULL AND e.sent_at IS NULL AND e.email_mcp_msgid IS NULL
 AND e.smtp_message_id IS NULL AND e.crm_event_id IS NULL AND e.scheduled_at IS NULL
 AND e.transport_job_account_id IS NULL
 AND EXISTS(SELECT 1 FROM customers c WHERE c.id=e.customer_id AND c.owner_user_id=actor_arg)
 AND EXISTS(SELECT 1 FROM crm_users u WHERE u.id=actor_arg AND u.status='active' AND u.role IN ('sales','admin'))
 AND EXISTS(SELECT 1 FROM user_channel_bindings b WHERE b.user_id=actor_arg AND b.account_id=account_arg
   AND b.permission='owner' AND b.active=1)
 AND NOT EXISTS(SELECT 1 FROM personal_email_handoff_intents i WHERE i.email_id=e.id)
 AND NOT EXISTS(SELECT 1 FROM personal_email_immediate_intents i WHERE i.email_id=e.id);
 IF NOT FOUND THEN RETURN false; END IF;
 UPDATE approval_request_authorizations SET consumed_at=clock_timestamp() WHERE token=token_arg;
 RETURN true;
END"""
FUNCS=(
 ("issue_human_approval","actor_arg text,email_arg text,digest_arg text","uuid",ISSUE,("p3_approval_authorizer",)),
 ("bind_human_approval","token_arg uuid,actor_arg text,email_arg text,digest_arg text","boolean",BIND,("p3_approval_writer",)),
 ("rebind_human_approval","token_arg uuid,actor_arg text,email_arg text,account_arg text,old_arg text,sender_arg text,signature_arg text,new_arg text,stamp_arg text","boolean",REBIND,("p3_approval_writer",)),
 ("apply_human_approval","token_arg uuid,actor_arg text,email_arg text,account_arg text,digest_arg text,stamp_arg text","boolean",APPLY,("p3_approval_writer",)),
)
GRANTS=(
 "GRANT USAGE ON SCHEMA p3_evidence TO p3_approval_authorizer",
 "GRANT SELECT,INSERT,UPDATE ON approval_request_authorizations TO p3_approval_guard",
 "GRANT SELECT(id,sales_owner_user_id,mailbox_account_id,status,approval_status,approved_at,approved_content_hash,content_hash,review_held_at,sent_at,email_mcp_msgid,smtp_message_id,crm_event_id,scheduled_at,transport_job_account_id,customer_id,sender_identity_hash,signature_snapshot_hash,reply_to_inbound_id,ai_metadata_json,send_at_beijing) ON email_outbox TO p3_approval_guard",
 "GRANT SELECT(id,owner_user_id) ON customers TO p3_approval_guard",
 "GRANT SELECT(id,status,role) ON crm_users TO p3_approval_guard",
 "GRANT SELECT(user_id,account_id,permission,active) ON user_channel_bindings TO p3_approval_guard",
 "GRANT SELECT(email_id) ON personal_email_handoff_intents,personal_email_immediate_intents TO p3_approval_guard",
 "GRANT UPDATE("+FIELDS+",updated_at) ON email_outbox TO p3_approval_guard",
 "REVOKE UPDATE("+FIELDS+") ON email_outbox FROM p3_approval_writer",
)
def source_digest():
    return digest([VERSION,NAME,DDL,FUNCS,GRANTS])
PIN="fc84907fd4ce4c027d63d0c6559fa4e68a82ffca035def60624946a083eb5eaa"

def catalog(c):
    functions=c.execute("""SELECT p.proname,pg_get_functiondef(p.oid),p.proacl::text,
       pg_get_userbyid(p.proowner),p.prosecdef
       FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
       WHERE n.nspname='p3_evidence' AND p.proname=ANY(%s) ORDER BY p.proname""",
       ([f[0] for f in FUNCS],)).fetchall()
    if len(functions)!=len(FUNCS) or any(r[3]!="p3_approval_guard" or not r[4] for r in functions):
        raise RuntimeError("Approval authorization functions missing or untrusted")
    cols=c.execute("""SELECT a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,a.attacl::text,
       pg_get_expr(d.adbin,d.adrelid) FROM pg_attribute a
       LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
       WHERE a.attrelid='p3_evidence.approval_request_authorizations'::regclass
         AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum""").fetchall()
    constraints=c.execute("""SELECT conname,pg_get_constraintdef(oid),convalidated FROM pg_constraint
        WHERE conrelid='p3_evidence.approval_request_authorizations'::regclass ORDER BY conname""").fetchall()
    acl=c.execute("""SELECT relacl::text,pg_get_userbyid(relowner) FROM pg_class
        WHERE oid='p3_evidence.approval_request_authorizations'::regclass""").fetchall()
    for field in FIELDS.split(","):
        if c.execute("SELECT has_column_privilege('p3_approval_writer','p3_evidence.email_outbox',%s,'UPDATE')",(field,)).fetchone()[0]:
            raise RuntimeError("Direct approval update privilege present")
    for role in ("p3_approval_writer","p3_approval_authorizer"):
        for priv in ("SELECT","INSERT","UPDATE","DELETE","TRUNCATE"):
            if c.execute("SELECT has_table_privilege(%s,'p3_evidence.approval_request_authorizations',%s)",(role,priv)).fetchone()[0]:
                raise RuntimeError("Direct authorization table privilege present")
    baseline=c.execute("SELECT name,source_sha256,catalog_sha256 FROM approval_schema_versions WHERE version=1").fetchone()
    if not baseline or tuple(baseline)[:2]!=(V1.NAME,V1.PIN):
        raise RuntimeError("Approval V1 ledger mismatch")
    return digest([tuple(baseline),V1.catalog(c),*[[tuple(r) for r in rows] for rows in (functions,cols,constraints,acl)]])

def install(c):
    require_private_admin(c)
    if source_digest()!=PIN:raise RuntimeError("Approval authorization source drift")
    if c.execute("SELECT 1 FROM approval_schema_versions WHERE version=1").fetchone() is None:
        raise RuntimeError("Approval schema V1 required")
    existing=c.execute("SELECT name,source_sha256,catalog_sha256 FROM approval_schema_versions WHERE version=2").fetchone()
    if existing:
        if tuple(existing)!=(NAME,PIN,catalog(c)):raise RuntimeError("Approval authorization schema drift")
        return False
    assert not V1.install(c)
    c.execute(DDL)
    for statement in GRANTS:c.execute(statement)
    for name,args,returns,body,grantees in FUNCS:
        definer(c,SCHEMA,name,args,returns,body,"p3_approval_guard",grantees)
    c.execute("INSERT INTO approval_schema_versions(version,name,source_sha256,catalog_sha256) VALUES(%s,%s,%s,%s)",
              (VERSION,NAME,PIN,catalog(c)))
    return True
