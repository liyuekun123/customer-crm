"""Read-only PG bounce readiness, using existing contact acceptance rules."""
import email_bounce_service as EBS
import task_work_service as TWS


def resume_evidence(c,task):
    if c.execute("SELECT session_user::text").fetchone()[0]!="p3_task_context_reader" or c.execute("SHOW transaction_read_only").fetchone()[0]!="on":
        raise PermissionError("Private read-only task context required")
    cid=task["customer_id"]
    eid=task.get("event_id")
    bounce=None
    if eid:
        bounce=c.execute("""SELECT * FROM email_bounces WHERE event_id=%s AND customer_id=%s
             AND match_status IN ('applied','contact_only')
             ORDER BY COALESCE(bounced_at,updated_at,created_at) DESC NULLS LAST,id COLLATE "C" DESC LIMIT 1""",(eid,cid)).fetchone()
    if bounce is None:
        bounce=c.execute("""SELECT * FROM email_bounces WHERE customer_id=%s
             AND match_status IN ('applied','contact_only')
             ORDER BY COALESCE(bounced_at,updated_at,created_at) DESC NULLS LAST,id COLLATE "C" DESC LIMIT 1""",(cid,)).fetchone()

    def email_for(row):
        contacts=c.execute("SELECT * FROM contacts WHERE customer_id=%s",(cid,)).fetchall()
        history=c.execute("""SELECT DISTINCT bounce_addr FROM events
            WHERE customer_id=%s AND TRIM(COALESCE(bounce_addr,''))<>''""",(cid,)).fetchall()
        return EBS.select_accepted_email_from_contacts(contacts,bounced_email=str(row.get("recipient") or ""),
            preferred_contact_id=row.get("fallback_contact_id"),historical_bounced_emails=[x["bounce_addr"] for x in history])

    def whatsapp_for():
        contacts=c.execute("""SELECT * FROM contacts WHERE customer_id=%s
            AND TRIM(COALESCE(whatsapp,''))<>''""",(cid,)).fetchall()
        def evidence_for(contact):
            def load(kind):
                if kind=="inbound":
                    return c.execute("""SELECT id,phone_e164,event_id FROM whatsapp_inbound
                        WHERE customer_id=%s AND contact_id=%s AND match_status='imported'
                        ORDER BY updated_at DESC NULLS LAST,id COLLATE "C" DESC""",(cid,contact["id"])).fetchall()
                if kind=="sent":
                    return c.execute("""SELECT id,phone_e164,sent_event_id FROM whatsapp_outbox
                        WHERE customer_id=%s AND contact_id=%s AND status='sent'
                        ORDER BY COALESCE(executed_at,updated_at,created_at) DESC NULLS LAST,id COLLATE "C" DESC""",(cid,contact["id"])).fetchall()
                if kind=="lookup":
                    return c.execute("""SELECT pc.id,pc.candidate_id,pc.whatsapp,pc.wa_lookup_status,
                        pc.wa_checked_at,pc.wa_lookup_source FROM prospect_contacts pc
                        JOIN prospect_candidates p ON p.id=pc.candidate_id
                        WHERE p.crm_customer_id=%s AND pc.wa_lookup_status='registered'""",(cid,)).fetchall()
                raise ValueError("Unknown evidence type")
            return EBS.accepted_whatsapp_evidence_from_rows(contact,load)
        return EBS.select_accepted_whatsapp_from_contacts(contacts,evidence_for)
    return TWS.bounce_resume_from_evidence(dict(bounce) if bounce else None,email_for,whatsapp_for)
