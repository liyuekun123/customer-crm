"""Private PG V6: restrict receipt, review state and audit writes."""
from postgres_p3_approval_schema import require_private_admin,digest
from postgres_p3_permissions import definer
import postgres_p3_approval_write_scope as V5

VERSION=6
NAME="receipt-and-review-write-scope"
FIELDS="email_id,mailbox_account_id,sales_owner_user_id,approved_by_user_id,approved_content_hash,approval_timestamp,manifest_json,manifest_hash"
PRE="""BEGIN
 IF session_user <> 'p3_approval_writer' THEN RAISE EXCEPTION 'invalid approval role' USING ERRCODE='42501'; END IF;
 PERFORM lock_approval_evidence();
"""
OWNER="""e.sales_owner_user_id=actor_arg
 AND EXISTS(SELECT 1 FROM customers c WHERE c.id=e.customer_id AND c.owner_user_id=actor_arg)
 AND EXISTS(SELECT 1 FROM crm_users u WHERE u.id=actor_arg AND u.status='active' AND u.role IN ('admin','sales'))
 AND EXISTS(SELECT 1 FROM user_channel_bindings b WHERE b.user_id=actor_arg AND b.account_id=e.mailbox_account_id AND b.active=1 AND b.permission='owner')
 AND e.sent_at IS NULL AND e.scheduled_at IS NULL AND e.email_mcp_msgid IS NULL
 AND e.smtp_message_id IS NULL AND e.crm_event_id IS NULL AND e.transport_job_account_id IS NULL
 AND NOT EXISTS(SELECT 1 FROM personal_email_handoff_intents i WHERE i.email_id=e.id)
 AND NOT EXISTS(SELECT 1 FROM personal_email_immediate_intents i WHERE i.email_id=e.id)"""
POST=PRE+""" IF NOT EXISTS(SELECT 1 FROM approval_request_authorizations t JOIN email_outbox e ON e.id=t.email_id
 WHERE t.token=token_arg AND t.actor=actor_arg AND t.email_id=email_arg
 AND t.bound_xid=txid_current() AND t.consumed_at IS NOT NULL
 AND e.status='approved' AND e.approval_status='approved' AND e.review_held_at IS NULL
 AND e.approved_at IS NOT NULL AND e.approved_by_user_id=actor_arg
 AND e.approved_content_hash=e.content_hash AND e.content_hash=COALESCE(t.rebound_digest,t.expected_digest)
 AND """+OWNER+""") THEN RAISE EXCEPTION 'receipt authorization missing' USING ERRCODE='42501'; END IF;
"""
INSERT=POST+"""
 INSERT INTO personal_email_attachment_receipts("""+FIELDS+""")
 SELECT e.id,e.mailbox_account_id,actor_arg,actor_arg,e.content_hash,e.approved_at,manifest_arg,hash_arg
 FROM email_outbox e WHERE e.id=email_arg
 AND jsonb_typeof(manifest_arg::jsonb)='array'
 AND jsonb_array_length(manifest_arg::jsonb)>0
 AND hash_arg=encode(sha256(convert_to(manifest_arg,'UTF8')),'hex')
 AND e.attachments_json IS NOT NULL AND e.attachments_json NOT IN ('','[]')
 ON CONFLICT(email_id) DO NOTHING;
 RETURN FOUND;
END"""
ARCHIVE=POST+"""
 INSERT INTO personal_email_attachment_receipt_history("""+FIELDS+""",archived_at)
 SELECT r.email_id,r.mailbox_account_id,r.sales_owner_user_id,r.approved_by_user_id,
 r.approved_content_hash,r.approval_timestamp,r.manifest_json,r.manifest_hash,clock_timestamp()::text
 FROM personal_email_attachment_receipts r JOIN email_outbox e ON e.id=r.email_id
 WHERE r.email_id=email_arg AND r.mailbox_account_id=e.mailbox_account_id
 AND r.sales_owner_user_id=actor_arg AND r.approved_by_user_id=actor_arg
 ON CONFLICT(email_id,approved_content_hash,approval_timestamp) DO NOTHING;
 RETURN FOUND;
END"""
REMOVE=POST+"""
 DELETE FROM personal_email_attachment_receipts r USING email_outbox e,personal_email_attachment_receipt_history h
 WHERE r.email_id=email_arg AND e.id=r.email_id AND r.mailbox_account_id=e.mailbox_account_id
 AND r.sales_owner_user_id=actor_arg AND r.approved_by_user_id=actor_arg
 AND h.email_id=r.email_id AND h.mailbox_account_id=r.mailbox_account_id
 AND h.sales_owner_user_id=r.sales_owner_user_id AND h.approved_by_user_id=r.approved_by_user_id
 AND h.approved_content_hash=r.approved_content_hash AND h.approval_timestamp=r.approval_timestamp
 AND h.manifest_json=r.manifest_json AND h.manifest_hash=r.manifest_hash;
 RETURN FOUND;
END"""
HOLD="""DECLARE previous text; audit_actor text; audit_reason text;
"""+PRE+"""
 SELECT e.review_held_at INTO previous FROM email_outbox e WHERE e.id=email_arg
 AND e.status IN ('draft','awaiting_approval') AND e.approval_status<>'approved'
 AND e.approved_at IS NULL AND e.approved_content_hash IS NULL AND """+OWNER+""";
 IF NOT FOUND OR (previous IS NOT NULL)=held_arg THEN RETURN false; END IF;
 IF NOT held_arg THEN
   SELECT actor,reason INTO audit_actor,audit_reason FROM change_log
   WHERE entity='email_outbox' AND entity_id=email_arg AND field='review_held_at'
   AND new_value IS NOT NULL AND trim(new_value)<>''
   ORDER BY id DESC LIMIT 1;
   IF NOT FOUND OR NOT COALESCE(
      ((audit_actor='web' OR audit_actor='usr_alex' OR left(audit_actor,4)='usr_')
       AND (audit_reason LIKE '人工挂起待审核%' OR audit_reason LIKE '人工挂起待审%' OR audit_reason LIKE '本人挂起待审%'))
      OR (audit_actor='lanjing_generic_review_worker' AND audit_reason LIKE '低优先级通用邮箱稿进入限时联系人复查%'
       AND EXISTS(SELECT 1 FROM lanjing_generic_draft_reviews WHERE email_id=email_arg
        AND state='research' AND reason='bounded_contact_research' AND held_at=previous)),false)
      OR EXISTS(SELECT 1 FROM lanjing_generic_draft_reviews WHERE email_id=email_arg AND
        (reason='sales_referral_prohibited' OR state='waiting_qualified_contact'))
      OR EXISTS(SELECT 1 FROM crm_intake_trial_jobs WHERE outbox_id=email_arg AND stage='named_priority_redraft')
   THEN RETURN false; END IF;
 END IF;
 UPDATE email_outbox SET review_held_at=CASE WHEN held_arg THEN stamp_arg ELSE NULL END,updated_at=stamp_arg
 WHERE id=email_arg;
 IF NOT held_arg THEN
   UPDATE lanjing_generic_draft_reviews SET state='released',reason='human_manual_resume',updated_at=stamp_arg
   WHERE email_id=email_arg AND held_at=previous AND state='research' AND reason='bounded_contact_research';
 END IF;
 INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,reason,changed_at)
 VALUES('email_outbox',email_arg,'review_held_at',previous,CASE WHEN held_arg THEN stamp_arg ELSE NULL END,
 actor_arg,CASE WHEN held_arg THEN '本人挂起待审；不批准、不排程、不发送' ELSE '本人恢复待审；需要重新审批' END,stamp_arg);
 RETURN true;
END"""
TRACK_AUDIT="""BEGIN
 IF session_user='p3_approval_writer' AND OLD.rendered_hash IS DISTINCT FROM NEW.rendered_hash THEN
 INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,reason,changed_at)
 VALUES('email_engagement_manifests',NEW.email_id,'rendered_hash',OLD.rendered_hash,NEW.rendered_hash,
 NEW.sender_user_id,'仅更新发送时间；追踪 HTML/Token 未变，仍需本人重新审批',
 to_char(clock_timestamp() AT TIME ZONE 'Asia/Shanghai','YYYY-MM-DD HH24:MI:SS'));
 END IF;
 RETURN NULL;
END"""
COMMIT_CHECK="""DECLARE target_id text; target_actor text; target_account text;
BEGIN
 IF session_user<>'p3_approval_writer' THEN RETURN NULL; END IF;
 IF TG_TABLE_NAME='email_account_signatures' THEN
   target_account=NEW.account_id;
   IF NOT EXISTS(SELECT 1 FROM approval_request_authorizations t JOIN email_outbox e ON e.id=t.email_id
      WHERE t.bound_xid=txid_current() AND t.consumed_at IS NOT NULL AND t.actor=NEW.updated_by_user_id
      AND e.mailbox_account_id=target_account)
    OR EXISTS(SELECT 1 FROM approval_request_authorizations t JOIN email_outbox e ON e.id=t.email_id
      WHERE t.bound_xid=txid_current() AND t.consumed_at IS NULL AND t.actor=NEW.updated_by_user_id
      AND e.mailbox_account_id=target_account)
   THEN RAISE EXCEPTION 'signature initialization requires completed approval' USING ERRCODE='23514'; END IF;
   RETURN NULL;
 END IF;
 IF TG_TABLE_NAME='email_engagement_manifests' THEN
   target_id=NEW.email_id; target_actor=NEW.sender_user_id;
 ELSE
   target_id=NEW.id; target_actor=NEW.sales_owner_user_id;
   IF NEW.status='approved' AND NOT EXISTS(SELECT 1 FROM email_outbox e WHERE e.id=target_id AND
     ((COALESCE(e.attachments_json,'[]') IN ('','[]') AND NOT EXISTS(SELECT 1 FROM personal_email_attachment_receipts r WHERE r.email_id=e.id))
     OR (COALESCE(e.attachments_json,'[]') NOT IN ('','[]') AND EXISTS(SELECT 1 FROM personal_email_attachment_receipts r
      WHERE r.email_id=e.id AND r.mailbox_account_id=e.mailbox_account_id AND r.sales_owner_user_id=e.sales_owner_user_id
      AND r.approved_by_user_id=e.approved_by_user_id AND r.approved_content_hash=e.approved_content_hash
      AND r.approval_timestamp=e.approved_at))))
   THEN RAISE EXCEPTION 'approved attachment evidence incomplete' USING ERRCODE='23514'; END IF;
 END IF;
 IF NOT EXISTS(SELECT 1 FROM approval_request_authorizations t WHERE t.email_id=target_id
   AND t.actor=target_actor AND t.bound_xid=txid_current() AND t.consumed_at IS NOT NULL)
   OR EXISTS(SELECT 1 FROM approval_request_authorizations t WHERE t.email_id=target_id
   AND t.actor=target_actor AND t.bound_xid=txid_current() AND t.consumed_at IS NULL)
 THEN RAISE EXCEPTION 'approval side effects require completed approval' USING ERRCODE='23514'; END IF;
 RETURN NULL;
END"""
FUNCS=(
 ("freeze_approval_receipt","token_arg uuid,actor_arg text,email_arg text,manifest_arg text,hash_arg text","boolean",INSERT,("p3_approval_writer",)),
 ("archive_approval_receipt","token_arg uuid,actor_arg text,email_arg text","boolean",ARCHIVE,("p3_approval_writer",)),
 ("remove_archived_approval_receipt","token_arg uuid,actor_arg text,email_arg text","boolean",REMOVE,("p3_approval_writer",)),
 ("change_approval_review_hold","actor_arg text,email_arg text,held_arg boolean,stamp_arg text","boolean",HOLD,("p3_approval_writer",)),
 ("audit_approval_tracking_change","","trigger",TRACK_AUDIT,()),
 ("require_completed_approval","","trigger",COMMIT_CHECK,()),
)
GRANTS=(
 "GRANT SELECT(approved_by_user_id,attachments_json) ON email_outbox TO p3_approval_guard",
 "GRANT UPDATE(review_held_at) ON email_outbox TO p3_approval_guard",
 "GRANT SELECT,INSERT,DELETE ON personal_email_attachment_receipts TO p3_approval_guard",
 "GRANT SELECT,INSERT ON personal_email_attachment_receipt_history TO p3_approval_guard",
 "GRANT SELECT(email_id,state,reason,held_at),UPDATE(state,reason,updated_at) ON lanjing_generic_draft_reviews TO p3_approval_guard",
 "GRANT SELECT(outbox_id,stage) ON crm_intake_trial_jobs TO p3_approval_guard",
 "GRANT SELECT(id,entity,entity_id,field,actor,reason,new_value),INSERT(entity,entity_id,field,old_value,new_value,actor,reason,changed_at) ON change_log TO p3_approval_guard",
 "REVOKE INSERT,DELETE ON personal_email_attachment_receipts FROM p3_approval_writer",
 "REVOKE INSERT ON personal_email_attachment_receipt_history FROM p3_approval_writer",
 "REVOKE UPDATE(review_held_at,updated_at) ON email_outbox FROM p3_approval_writer",
 "REVOKE UPDATE(state,reason,updated_at) ON lanjing_generic_draft_reviews FROM p3_approval_writer",
 "REVOKE INSERT(entity,entity_id,field,old_value,new_value,actor,reason,changed_at) ON change_log FROM p3_approval_writer",
)
TRIGGERS=(
 "CREATE TRIGGER approval_tracking_audit AFTER UPDATE OF rendered_hash ON email_engagement_manifests FOR EACH ROW EXECUTE FUNCTION audit_approval_tracking_change()",
 "CREATE CONSTRAINT TRIGGER approval_tracking_commit AFTER UPDATE ON email_engagement_manifests DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (OLD.rendered_hash IS DISTINCT FROM NEW.rendered_hash) EXECUTE FUNCTION require_completed_approval()",
 "CREATE CONSTRAINT TRIGGER approval_signature_commit AFTER INSERT ON email_account_signatures DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION require_completed_approval()",
 "CREATE CONSTRAINT TRIGGER approval_outbox_commit AFTER UPDATE ON email_outbox DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (OLD.content_hash IS DISTINCT FROM NEW.content_hash OR (OLD.status IS DISTINCT FROM NEW.status AND NEW.status='approved')) EXECUTE FUNCTION require_completed_approval()",
)

def catalog(c):
    f=c.execute("""SELECT p.proname,pg_get_functiondef(p.oid),p.proacl::text,pg_get_userbyid(p.proowner),p.prosecdef
      FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='p3_evidence'
      AND p.proname=ANY(%s) ORDER BY p.proname""",([x[0] for x in FUNCS],)).fetchall()
    if len(f)!=len(FUNCS) or any(r[3]!="p3_approval_guard" or not r[4] for r in f):raise RuntimeError("Receipt guard drift")
    t=c.execute("""SELECT tgenabled,pg_get_triggerdef(oid) FROM pg_trigger
      WHERE tgname IN ('approval_tracking_audit','approval_tracking_commit','approval_signature_commit','approval_outbox_commit')
      AND tgrelid IN ('p3_evidence.email_engagement_manifests'::regclass,'p3_evidence.email_account_signatures'::regclass,'p3_evidence.email_outbox'::regclass)
      ORDER BY tgname""").fetchall()
    if len(t)!=len(TRIGGERS) or any(r[0]!="O" for r in t):raise RuntimeError("Approval commit or audit trigger drift")
    for table,priv in (("personal_email_attachment_receipts","INSERT"),("personal_email_attachment_receipt_history","INSERT"),
                       ("change_log","INSERT"),("lanjing_generic_draft_reviews","UPDATE"),("email_outbox","UPDATE")):
        if c.execute("SELECT has_any_column_privilege('p3_approval_writer',%s,%s)",("p3_evidence."+table,priv)).fetchone()[0]:
            raise RuntimeError("Direct approval mutation privilege present")
    if c.execute("SELECT has_table_privilege('p3_approval_writer','p3_evidence.personal_email_attachment_receipts','DELETE')").fetchone()[0]:
        raise RuntimeError("Direct receipt deletion privilege present")
    return digest([[tuple(r) for r in rows] for rows in (f,t)])

def install(c):
    require_private_admin(c)
    if V5.install(c):raise RuntimeError("V5 must already exist")
    source=digest([VERSION,NAME,FUNCS,GRANTS,TRIGGERS])
    row=c.execute("SELECT name,source_sha256,catalog_sha256 FROM approval_schema_versions WHERE version=6").fetchone()
    if row:
        if tuple(row)!=(NAME,source,catalog(c)):raise RuntimeError("Receipt scope drift")
        return False
    for statement in GRANTS:c.execute(statement)
    for table in ("change_log","personal_email_attachment_receipt_history"):
        seq=c.execute("SELECT pg_get_serial_sequence(%s,'id')",("p3_evidence."+table,)).fetchone()[0]
        if seq:
            c.execute("GRANT USAGE ON SEQUENCE "+seq+" TO p3_approval_guard")
            c.execute("REVOKE USAGE ON SEQUENCE "+seq+" FROM p3_approval_writer")
    for name,args,returns,body,roles in FUNCS:
        definer(c,"p3_evidence",name,args,returns,body,"p3_approval_guard",roles)
    for statement in TRIGGERS:c.execute(statement)
    c.execute("INSERT INTO approval_schema_versions(version,name,source_sha256,catalog_sha256) VALUES(%s,%s,%s,%s)",(VERSION,NAME,source,catalog(c)))
    return True
