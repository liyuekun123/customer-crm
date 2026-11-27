"""Fixed persistence contracts for already-validated drafts.

These are not authorization or send entry points. Existing services still
perform recipient, sender freeze, hash, audit and approval checks. PG is
isolated until those full services are ported.
"""
import database_access as DB

FOLLOWUP_FIELDS=tuple("""id customer_id contact_id task_id to_addr cc subject body_text body_html
attachments_json send_at_beijing send_at_utc status approval_status content_hash in_reply_to
references_json created_at updated_at ai_provider ai_model ai_prompt_version ai_context_hash ai_metadata_json""".split())
REPLY_FIELDS=tuple("""id customer_id contact_id task_id reply_to_inbound_id in_reply_to references_json
to_addr cc subject body_text body_html attachments_json send_at_beijing send_at_utc status
approval_status content_hash ai_metadata_json ai_provider ai_model ai_prompt_version created_at updated_at""".split())
WA_FIELDS=tuple("""id customer_id contact_id task_id recipient_name phone_e164 message send_at_beijing
mode status approval_status content_hash created_at updated_at ai_provider ai_model ai_prompt_version
ai_context_hash ai_metadata_json""".split())


def _insert_statement(table,fields):
    # All identifiers are fixed module constants; values are driver parameters.
    prefix="INSERT INTO "+table+"("+",".join(fields)+") VALUES("
    return DB.Statement(prefix+",".join(":"+f for f in fields)+")",
        prefix+",".join("%("+f+")s" for f in fields)+")",fields)


FOLLOWUP=_insert_statement("email_outbox",FOLLOWUP_FIELDS)
REPLY=_insert_statement("email_outbox",REPLY_FIELDS)
WHATSAPP=_insert_statement("whatsapp_outbox",WA_FIELDS)
HOLD=DB.Statement("""UPDATE email_outbox SET review_held_at=:new,updated_at=:stamp
    WHERE id=:id AND sales_owner_user_id=:uid AND status IN ('draft','awaiting_approval')
    AND approval_status!='approved' AND
    ((:held=1 AND review_held_at IS NULL) OR (:held=0 AND review_held_at IS NOT NULL))""",
    """UPDATE email_outbox SET review_held_at=%(new)s,updated_at=%(stamp)s
    WHERE id=%(id)s AND sales_owner_user_id=%(uid)s AND status IN ('draft','awaiting_approval')
    AND approval_status!='approved' AND
    ((%(held)s=1 AND review_held_at IS NULL) OR (%(held)s=0 AND review_held_at IS NOT NULL))""",
    ("new","stamp","id","uid","held"))


def insert_sqlite(conn,statement,values):
    if len(values)!=len(statement.parameters):raise ValueError("Wrong draft fields")
    return statement.execute(conn,**dict(zip(statement.parameters,values)))


def review_hold_cas(conn,*,email_id,uid,held,stamp):
    return HOLD.execute(conn,new=stamp if held else None,stamp=stamp,id=email_id,uid=uid,held=int(held)).rowcount

# Final CAS after ALL existing human approval gates. No PG caller is
# granted approval mutation authority until the remaining gates are ported.
APPROVE=DB.Statement("""UPDATE email_outbox SET status='approved',
 approval_status='approved',approved_at=:stamp,approved_by_user_id=:uid,
 approved_by=:uid,approved_content_hash=:digest,updated_at=:stamp
 WHERE id=:eid AND sales_owner_user_id=:uid AND mailbox_account_id=:account
 AND status IN ('draft','awaiting_approval') AND approved_at IS NULL
 AND approved_content_hash IS NULL AND content_hash=:digest AND review_held_at IS NULL""",
 """UPDATE email_outbox SET status='approved',
 approval_status='approved',approved_at=%(stamp)s,approved_by_user_id=%(uid)s,
 approved_by=%(uid)s,approved_content_hash=%(digest)s,updated_at=%(stamp)s
 WHERE id=%(eid)s AND sales_owner_user_id=%(uid)s AND mailbox_account_id=%(account)s
 AND status IN ('draft','awaiting_approval') AND approved_at IS NULL
 AND approved_content_hash IS NULL AND content_hash=%(digest)s AND review_held_at IS NULL""",
 ("stamp","uid","digest","eid","account"))
