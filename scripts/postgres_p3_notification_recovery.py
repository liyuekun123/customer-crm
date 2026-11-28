"""Private PG notification evidence lock, only for isolated rehearsals."""
from postgres_p3_permissions import definer
from postgres_p3_approval_schema import require_private_admin

BODY="""DECLARE result jsonb;
BEGIN
 IF session_user<>'p3_notification_recovery' THEN RAISE EXCEPTION 'notification role required' USING ERRCODE='42501'; END IF;
 IF channel_arg='Email' AND delivery_arg THEN
   SELECT jsonb_build_object('id',id,'status',status,'needs_attention',needs_attention,
     'updated_at',updated_at,'delivery_status',delivery_status,'smtp_status',smtp_status,
     'archive_status',archive_status,'crm_event_id',crm_event_id,'sent_at',sent_at)
   INTO result FROM email_outbox WHERE id=oid_arg FOR SHARE;
 ELSIF channel_arg='Email' AND NOT delivery_arg THEN
   SELECT jsonb_build_object('id',id,'status',status,'needs_attention',needs_attention,'updated_at',updated_at)
   INTO result FROM email_outbox WHERE id=oid_arg FOR SHARE;
 ELSIF channel_arg='WhatsApp' AND NOT delivery_arg THEN
   SELECT jsonb_build_object('id',id,'status',status,'needs_attention',needs_attention,'updated_at',updated_at)
   INTO result FROM whatsapp_outbox WHERE id=oid_arg FOR SHARE;
 ELSE RAISE EXCEPTION 'unsupported recovery evidence' USING ERRCODE='22023';
 END IF;
 RETURN result;
END"""

def install(c):
    require_private_admin(c)
    c.execute("SET LOCAL search_path TO p3_worker,pg_catalog")
    c.execute("CREATE ROLE p3_notification_guard NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS")
    for stmt in (
        "GRANT USAGE ON SCHEMA p3_worker TO p3_notification_guard,p3_notification_recovery",
        "GRANT SELECT(id,status,needs_attention,updated_at,delivery_status,smtp_status,archive_status,crm_event_id,sent_at),UPDATE(id) ON email_outbox TO p3_notification_guard",
        "GRANT SELECT(id,status,needs_attention,updated_at),UPDATE(id) ON whatsapp_outbox TO p3_notification_guard",
        "GRANT SELECT(id,kind,dedupe_key,outbox_id,is_resolved,updated_at),UPDATE(is_resolved,resolved_at,updated_at) ON crm_notifications TO p3_notification_recovery",
        "GRANT INSERT(entity,entity_id,field,old_value,new_value,actor,reason,worker_run_id,changed_at) ON change_log TO p3_notification_recovery",
    ):c.execute(stmt)
    seq=c.execute("SELECT pg_get_serial_sequence('p3_worker.change_log','id')").fetchone()[0]
    if seq:c.execute("GRANT USAGE ON SEQUENCE "+seq+" TO p3_notification_recovery")
    definer(c,"p3_worker","lock_notification_outbox","channel_arg text,oid_arg text,delivery_arg boolean",
            "jsonb",BODY,"p3_notification_guard",("p3_notification_recovery",))
