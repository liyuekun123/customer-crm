"""Narrow ancillary approval writes in private PG rehearsal.

Business proof remains in the Python gates; these functions enforce ticket,
actor, row and mutation scope independently of the application.
"""
from postgres_p3_approval_schema import require_private_admin,digest
from postgres_p3_permissions import definer
import postgres_p3_approval_lifecycle as V4

VERSION=5
NAME="approval-ancillary-write-scope"
BOUND="""EXISTS(SELECT 1 FROM approval_request_authorizations t
 JOIN email_outbox e ON e.id=t.email_id
 WHERE t.token=token_arg AND t.actor=actor_arg AND t.email_id=email_arg
 AND t.bound_xid=txid_current() AND t.consumed_at IS NULL
 AND t.expires_at>clock_timestamp() AND e.sales_owner_user_id=actor_arg
 AND e.content_hash=COALESCE(t.rebound_digest,t.expected_digest)
 AND e.status IN ('draft','awaiting_approval') AND e.approval_status<>'approved'
 AND e.approved_at IS NULL AND e.approved_content_hash IS NULL
 AND e.review_held_at IS NULL AND e.sent_at IS NULL
 AND e.scheduled_at IS NULL AND e.email_mcp_msgid IS NULL
 AND e.smtp_message_id IS NULL AND e.crm_event_id IS NULL
 AND e.transport_job_account_id IS NULL
 AND EXISTS(SELECT 1 FROM customers c WHERE c.id=e.customer_id AND c.owner_user_id=actor_arg)
 AND EXISTS(SELECT 1 FROM crm_users u WHERE u.id=actor_arg AND u.status='active' AND u.role IN ('admin','sales'))
 AND EXISTS(SELECT 1 FROM user_channel_bindings b WHERE b.user_id=actor_arg AND b.account_id=e.mailbox_account_id AND b.active=1 AND b.permission='owner')
 AND NOT EXISTS(SELECT 1 FROM personal_email_handoff_intents i WHERE i.email_id=e.id)
 AND NOT EXISTS(SELECT 1 FROM personal_email_immediate_intents i WHERE i.email_id=e.id))"""
PRE="""BEGIN
 IF session_user <> 'p3_approval_writer' THEN RAISE EXCEPTION 'invalid approval role' USING ERRCODE='42501'; END IF;
 PERFORM lock_approval_evidence();
 IF NOT """+BOUND+""" THEN RETURN false; END IF;
"""
TRACK=PRE+"""
 UPDATE email_engagement_manifests m SET rendered_hash=new_arg
 FROM email_outbox e
 WHERE e.id=email_arg AND e.content_hash=new_arg
 AND old_arg ~ '^[a-f0-9]{64}$' AND old_arg<>new_arg
 AND m.email_id=e.id AND m.rendered_hash=old_arg AND m.enabled=1
 AND m.revoked_at_utc IS NULL AND m.customer_id=e.customer_id
 AND m.contact_id=e.contact_id AND m.sender_user_id=actor_arg;
 RETURN FOUND;
END"""
SIGNATURE=PRE+"""
 IF actor_arg IS DISTINCT FROM 'usr_alex' OR account_arg IS DISTINCT FROM 'mail_alex_lanjing' THEN RETURN false; END IF;
 INSERT INTO email_account_signatures
 (account_id,signature_text,signature_html,show_logo,version,updated_by_user_id,updated_at)
 SELECT account_arg,text_arg,html_arg,s.show_logo,1,actor_arg,stamp_arg
 FROM email_signature_settings s JOIN email_outbox e ON e.id=email_arg
 WHERE s.company_id='LANJING' AND e.mailbox_account_id=account_arg
 AND e.sender_identity_hash IS NULL AND e.signature_snapshot_hash IS NULL
 AND e.ai_metadata_json::jsonb #>> '{step6_migrated_legacy,old_queue_status}'='cancelled'
 AND e.ai_metadata_json::jsonb #>> '{step6_migrated_legacy,original_send_at_beijing}'=e.send_at_beijing
 AND COALESCE(e.ai_metadata_json::jsonb #>> '{step6_migrated_legacy,approved_content_hash}','') ~ '^[a-f0-9]{64}$'
 AND COALESCE(e.ai_metadata_json::jsonb #>> '{step6_migrated_legacy,original_mail_msgid}','')<>''
 AND btrim(s.signature_text,E' \\t\\r\\n')=text_arg
 AND btrim(s.signature_html,E' \\t\\r\\n')=html_arg
 AND s.show_logo=logo_arg AND text_arg<>'' AND html_arg<>''
 ON CONFLICT(account_id) DO NOTHING;
 RETURN FOUND;
END"""
FUNCS=(
 ("rebind_approval_tracking","token_arg uuid,actor_arg text,email_arg text,old_arg text,new_arg text",TRACK),
 ("initialize_approval_legacy_signature","token_arg uuid,actor_arg text,email_arg text,account_arg text,text_arg text,html_arg text,logo_arg integer,stamp_arg text",SIGNATURE),
)
SIGNATURE_COLS="account_id,signature_text,signature_html,show_logo,version,updated_by_user_id,updated_at"
GRANTS=(
 "GRANT SELECT(contact_id) ON email_outbox TO p3_approval_guard",
 "GRANT SELECT ON email_engagement_manifests TO p3_approval_guard",
 "GRANT UPDATE(rendered_hash) ON email_engagement_manifests TO p3_approval_guard",
 "GRANT SELECT(signature_text,signature_html,show_logo,company_id) ON email_signature_settings TO p3_approval_guard",
 "GRANT SELECT(account_id),INSERT("+SIGNATURE_COLS+") ON email_account_signatures TO p3_approval_guard",
 "REVOKE UPDATE(rendered_hash) ON email_engagement_manifests FROM p3_approval_writer",
 "REVOKE INSERT("+SIGNATURE_COLS+") ON email_account_signatures FROM p3_approval_writer",
)

def source_digest():
    return digest([VERSION,NAME,FUNCS,GRANTS])

def catalog(c):
    functions=c.execute("""SELECT p.proname,pg_get_functiondef(p.oid),p.proacl::text,
        pg_get_userbyid(p.proowner),p.prosecdef FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='p3_evidence' AND p.proname=ANY(%s) ORDER BY p.proname""",
        ([f[0] for f in FUNCS],)).fetchall()
    if len(functions)!=len(FUNCS) or any(r[3]!="p3_approval_guard" or not r[4] for r in functions):
        raise RuntimeError("Ancillary approval guard missing")
    for role in ("p3_approval_writer","p3_approval_authorizer","p3_identity_reader","p3_evidence_reader"):
        for table,priv in (("email_account_signatures","INSERT"),("email_engagement_manifests","UPDATE")):
            if c.execute("SELECT has_any_column_privilege(%s,%s,%s)",(role,"p3_evidence."+table,priv)).fetchone()[0]:
                raise RuntimeError("Direct ancillary approval write privilege present")
    acl=c.execute("""SELECT r.relname,r.relacl::text,a.attname,a.attacl::text
        FROM pg_class r JOIN pg_attribute a ON a.attrelid=r.oid
        WHERE r.oid IN ('p3_evidence.email_account_signatures'::regclass,'p3_evidence.email_engagement_manifests'::regclass,'p3_evidence.email_signature_settings'::regclass)
        AND a.attnum>0 AND NOT a.attisdropped ORDER BY r.relname,a.attnum""").fetchall()
    return digest([[tuple(r) for r in rows] for rows in (functions,acl)])

def install(c):
    require_private_admin(c)
    V4.check(c)
    row=c.execute("SELECT name,source_sha256,catalog_sha256 FROM approval_schema_versions WHERE version=5").fetchone()
    if row:
        if tuple(row)!=(NAME,source_digest(),catalog(c)):raise RuntimeError("Ancillary write scope drift")
        return False
    for statement in GRANTS:c.execute(statement)
    for name,args,body in FUNCS:
        definer(c,"p3_evidence",name,args,"boolean",body,"p3_approval_guard",("p3_approval_writer",))
    c.execute("INSERT INTO approval_schema_versions(version,name,source_sha256,catalog_sha256) VALUES(%s,%s,%s,%s)",
              (VERSION,NAME,source_digest(),catalog(c)))
    return True
