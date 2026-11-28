"""Explicit read-only evidence port, isolated PG only; never grants approval."""
from database_access import Statement

TABLES=frozenset(("crm_qev_verifications","crm_qev_api_audit","email_outbox",
    "email_inbound","email_bounces","email_temporary_delivery_failures","contacts",
    "crm_intake_trial_jobs","lanjing_generic_draft_reviews","customers","tasks","events","change_log","channel_accounts","crm_customer_intake"))

class EvidenceRepository:
    def __init__(self,conn,*,dialect="sqlite"):
        self.conn=conn
        self.dialect=dialect
        if dialect=="postgresql":
            from postgres_rehearsal_adapter import require_transaction
            require_transaction(conn)
            if conn.execute("SELECT session_user::text").fetchone()[0]!="p3_evidence_reader":
                raise PermissionError("Trusted isolated evidence role required")
            self._require_snapshot()
            self.tables(TABLES)
        elif dialect!="sqlite":raise ValueError("Unsupported dialect")
    def _require_snapshot(self):
        from postgres_rehearsal_adapter import require_transaction
        require_transaction(self.conn)
        iso,ro=self.conn.execute("SELECT current_setting('transaction_isolation'),current_setting('transaction_read_only')").fetchone()
        if (iso,ro)!=("repeatable read","on"):
            raise RuntimeError("Evidence reader requires read-only repeatable read")
    def execute(self,stmt,**values):
        if self.dialect=="postgresql":self._require_snapshot()
        sql,args=stmt.bind(values,dialect=self.dialect)
        return self.conn.execute(sql,args)
    def tables(self,names):
        if not set(names)<=TABLES:raise ValueError("Unknown evidence relation")
        if self.dialect=="sqlite":
            return {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'") if r[0] in names}
        self._require_snapshot()
        present={r[0] for r in self.conn.execute("""SELECT c.relname FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n
             ON n.oid=c.relnamespace WHERE n.nspname='p3_evidence' AND c.relkind='r'""")}
        # Missing migrated evidence tables must never weaken a gate.
        if not set(names)<=present:raise RuntimeError("Required PG evidence schema missing")
        return set(names)
    def available(self,table):
        if table not in TABLES:raise ValueError("Unknown evidence relation")
        if self.dialect=="sqlite":
            return self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone() is not None
        return table in self.tables((table,))
    def qev(self,addr):return self.execute(QEV,addr=addr).fetchone()
    def commissioned(self):
        if self.dialect=="postgresql":self._require_snapshot()
        return bool(self.conn.execute("SELECT 1 FROM crm_qev_api_audit LIMIT 1").fetchone())
    def temporary(self,addr):return self.execute(TEMPORARY,addr=addr).fetchone()
    def reply_after(self,addr,at):return self.execute(REPLY_AFTER,addr=addr,at=at).fetchone()
    def positive_sent(self,addr,cid):
        return self.execute(SENT_CUST if cid else SENT,**({"addr":addr,"cid":cid} if cid else {"addr":addr})).fetchone()
    def positive_reply(self,addr,cid):
        return self.execute(REPLY_CUST if cid else REPLY,**({"addr":addr,"cid":cid} if cid else {"addr":addr})).fetchone()
    def later_negative(self,table,addr,at):return self.execute(NEGATIVE[table],addr=addr,at=at).fetchone()
    def exact_contacts(self,addr,cid,contact):
        return self.execute(CONTACTS[(bool(cid),bool(contact))],**dict(addr=addr,**({"cid":cid} if cid else {}),**({"contact":contact} if contact else {}))).fetchall()
    def contact_reply(self,cid,addr):return self.execute(CONTACT_REPLY,cid=cid,addr=addr).fetchone()
    def original_card(self,cid,contact):
        import lanjing_contact_priority as P
        return P.original_card_route(self.conn,cid,contact,repository=self)
    def card_rows(self,cid):
        return self.execute(CARD_ROWS,cid=cid).fetchall()
    def card_receipt(self,cid,actor,reason,source):
        return self.execute(CARD_RECEIPT,cid=cid,actor=actor,reason=reason,source=source).fetchone()
    def parent_rows(self,mid,cid):return self.execute(PARENTS,mid=mid,cid=cid).fetchall()
    def inbound_parent(self,eid):return self.execute(INBOUND,eid=eid).fetchone()
    def alex_account(self,account):return self.execute(ALEX,account=account).fetchone()
    def message_ids(self,mid):return self.execute(MESSAGE_IDS,mid=mid).fetchall()
    def country(self,cid):return self.execute(COUNTRY,cid=cid).fetchone()
    def purpose_task(self,tid):return self.execute(PURPOSE_TASK,tid=tid).fetchone()
    def confirmed_sends(self,cid):return self.execute(CONFIRMED_SENDS,cid=cid).fetchall()

    def editor_origin(self,eid,stamp):return self.execute(EDITOR_ORIGIN,eid=eid,stamp=stamp).fetchone()
    def form_task(self,tid):return self.execute(FORM_TASK,tid=tid).fetchone()
    def form_event(self,eid):return self.execute(FORM_EVENT,eid=eid).fetchone()
    def form_contact(self,cid,contact):return self.execute(FORM_CONTACT,cid=cid,contact=contact).fetchone()
    def replacement(self,eid):return self.execute(REPLACEMENT,eid=eid).fetchone()
    def outbox(self,eid):return self.execute(OUTBOX,eid=eid).fetchone()
    def last_hold(self,eid):return self.execute(LAST_HOLD,eid=eid).fetchone()
    def review(self,eid):return self.execute(REVIEW,eid=eid).fetchone()
    def customer_status(self,cid):return self.execute(CUSTOMER_STATUS,cid=cid).fetchone()
    def classified_contact(self,cid,addr):return self.execute(CLASSIFIED_CONTACT,cid=cid,addr=addr).fetchone()


QEV=Statement("SELECT * FROM crm_qev_verifications WHERE email=:addr","SELECT * FROM crm_qev_verifications WHERE email=%(addr)s",("addr",))
TEMPORARY=Statement("SELECT status_code,occurred_at,outbox_id FROM email_temporary_delivery_failures WHERE recipient=:addr ORDER BY occurred_at DESC,id DESC LIMIT 1",
 "SELECT status_code,occurred_at,outbox_id FROM email_temporary_delivery_failures WHERE recipient=%(addr)s ORDER BY occurred_at DESC NULLS LAST,id DESC LIMIT 1",("addr",))
REPLY_AFTER=Statement("SELECT 1 FROM email_inbound WHERE lower(trim(from_addr))=:addr AND kind='reply' AND match_status='applied' AND received_at_bj>:at LIMIT 1",
 "SELECT 1 FROM email_inbound WHERE lower(trim(from_addr))=%(addr)s AND kind='reply' AND match_status='applied' AND received_at_bj>%(at)s LIMIT 1",("addr","at"))
SENT=Statement("""SELECT id,sent_at,delivery_status FROM email_outbox WHERE lower(trim(to_addr))=:addr AND status='sent'
 AND sent_at IS NOT NULL AND trim(IFNULL(smtp_message_id,''))<>''
 AND (delivery_status='provider_delivered_correlated' OR (smtp_status='sent' AND delivery_status='smtp_accepted_all')) AND last_bounce_at IS NULL ORDER BY sent_at DESC LIMIT 1""",
 """SELECT id,sent_at,delivery_status FROM email_outbox WHERE lower(trim(to_addr))=%(addr)s AND status='sent'
 AND sent_at IS NOT NULL AND trim(COALESCE(smtp_message_id,''))<>''
 AND (delivery_status='provider_delivered_correlated' OR (smtp_status='sent' AND delivery_status='smtp_accepted_all')) AND last_bounce_at IS NULL ORDER BY sent_at DESC LIMIT 1""",("addr",))
SENT_CUST=Statement(SENT.sqlite.replace(" ORDER BY"," AND customer_id=:cid ORDER BY"),SENT.postgres_candidate.replace(" ORDER BY"," AND customer_id=%(cid)s ORDER BY"),("addr","cid"))
REPLY=Statement("""SELECT id,received_at_bj FROM email_inbound WHERE lower(trim(from_addr))=:addr AND kind='reply' AND match_status='applied'
 AND received_at_bj IS NOT NULL AND trim(IFNULL(message_id,''))<>'' AND ai_ignored_at IS NULL ORDER BY received_at_bj DESC LIMIT 1""",
 """SELECT id,received_at_bj FROM email_inbound WHERE lower(trim(from_addr))=%(addr)s AND kind='reply' AND match_status='applied'
 AND received_at_bj IS NOT NULL AND trim(COALESCE(message_id,''))<>'' AND ai_ignored_at IS NULL ORDER BY received_at_bj DESC LIMIT 1""",("addr",))
REPLY_CUST=Statement(REPLY.sqlite.replace(" ORDER BY"," AND customer_id=:cid ORDER BY"),REPLY.postgres_candidate.replace(" ORDER BY"," AND customer_id=%(cid)s ORDER BY"),("addr","cid"))
NEGATIVE={
 "email_bounces":Statement("SELECT 1 FROM email_bounces WHERE lower(trim(recipient))=:addr AND match_status='applied' AND bounced_at>=:at LIMIT 1",
 "SELECT 1 FROM email_bounces WHERE lower(trim(recipient))=%(addr)s AND match_status='applied' AND bounced_at>=%(at)s LIMIT 1",("addr","at")),
 "email_temporary_delivery_failures":Statement("SELECT 1 FROM email_temporary_delivery_failures WHERE lower(trim(recipient))=:addr AND occurred_at>=:at LIMIT 1",
 "SELECT 1 FROM email_temporary_delivery_failures WHERE lower(trim(recipient))=%(addr)s AND occurred_at>=%(at)s LIMIT 1",("addr","at")),
 "email_outbox":Statement("SELECT 1 FROM email_outbox WHERE lower(trim(to_addr))=:addr AND last_bounce_at>=:at LIMIT 1",
 "SELECT 1 FROM email_outbox WHERE lower(trim(to_addr))=%(addr)s AND last_bounce_at>=%(at)s LIMIT 1",("addr","at"))}
CONTACTS={}
for cid in (False,True):
    for contact in (False,True):
        CONTACTS[(cid,contact)]=Statement(
            "SELECT * FROM contacts WHERE lower(trim(email))=:addr"+(" AND customer_id=:cid" if cid else "")+(" AND id=:contact" if contact else ""),
            "SELECT * FROM contacts WHERE lower(trim(email))=%(addr)s"+(" AND customer_id=%(cid)s" if cid else "")+(" AND id=%(contact)s" if contact else ""),
            ("addr",)+(("cid",) if cid else ())+(("contact",) if contact else ()))
CONTACT_REPLY=Statement("SELECT 1 FROM email_inbound WHERE customer_id=:cid AND lower(trim(from_addr))=:addr AND kind='reply' AND match_status='applied' AND received_at_bj IS NOT NULL LIMIT 1",
 "SELECT 1 FROM email_inbound WHERE customer_id=%(cid)s AND lower(trim(from_addr))=%(addr)s AND kind='reply' AND match_status='applied' AND received_at_bj IS NOT NULL LIMIT 1",("cid","addr"))
PARENTS=Statement("SELECT * FROM email_outbox WHERE smtp_message_id=:mid AND customer_id=:cid",
 "SELECT * FROM email_outbox WHERE smtp_message_id=%(mid)s AND customer_id=%(cid)s",("mid","cid"))
INBOUND=Statement("SELECT * FROM email_inbound WHERE id=:eid","SELECT * FROM email_inbound WHERE id=%(eid)s",("eid",))
ALEX=Statement("SELECT address_normalized,company_id,channel,verification_status,enabled FROM channel_accounts WHERE id=:account",
 "SELECT address_normalized,company_id,channel,verification_status,enabled FROM channel_accounts WHERE id=%(account)s",("account",))
MESSAGE_IDS=Statement("SELECT id FROM email_outbox WHERE smtp_message_id=:mid","SELECT id FROM email_outbox WHERE smtp_message_id=%(mid)s",("mid",))

COUNTRY=Statement("SELECT country,tz FROM customers WHERE id=:cid","SELECT country,tz FROM customers WHERE id=%(cid)s",("cid",))
EDITOR_ORIGIN=Statement("""SELECT 1 FROM change_log WHERE entity='email_outbox' AND entity_id=:eid
 AND field='created' AND actor='web' AND old_value IS NULL AND new_value IN ('draft','awaiting_approval') AND changed_at=:stamp LIMIT 1""",
 """SELECT 1 FROM change_log WHERE entity='email_outbox' AND entity_id=%(eid)s
 AND field='created' AND actor='web' AND old_value IS NULL AND new_value IN ('draft','awaiting_approval') AND changed_at=%(stamp)s LIMIT 1""",("eid","stamp"))
FORM_TASK=Statement("SELECT customer_id,task_type,trigger_type,source_event_id FROM tasks WHERE id=:tid",
 "SELECT customer_id,task_type,trigger_type,source_event_id FROM tasks WHERE id=%(tid)s",("tid",))
FORM_EVENT=Statement("SELECT customer_id,contact_id,direction,channel,source,message_id FROM events WHERE id=:eid",
 "SELECT customer_id,contact_id,direction,channel,source,message_id FROM events WHERE id=%(eid)s",("eid",))
FORM_CONTACT=Statement("SELECT email,is_do_not_send,verify_result FROM contacts WHERE id=:contact AND customer_id=:cid",
 "SELECT email,is_do_not_send,verify_result FROM contacts WHERE id=%(contact)s AND customer_id=%(cid)s",("cid","contact"))
REPLACEMENT=Statement("SELECT 1 FROM crm_intake_trial_jobs WHERE outbox_id=:eid AND stage='named_priority_redraft'",
 "SELECT 1 FROM crm_intake_trial_jobs WHERE outbox_id=%(eid)s AND stage='named_priority_redraft'",("eid",))
OUTBOX=Statement("SELECT * FROM email_outbox WHERE id=:eid","SELECT * FROM email_outbox WHERE id=%(eid)s",("eid",))
LAST_HOLD=Statement("""SELECT actor,reason FROM change_log WHERE entity='email_outbox' AND entity_id=:eid
 AND field='review_held_at' AND new_value IS NOT NULL AND trim(new_value)<>'' ORDER BY id DESC LIMIT 1""",
 """SELECT actor,reason FROM change_log WHERE entity='email_outbox' AND entity_id=%(eid)s
 AND field='review_held_at' AND new_value IS NOT NULL AND trim(new_value)<>'' ORDER BY id DESC LIMIT 1""",("eid",))
REVIEW=Statement("SELECT state,reason FROM lanjing_generic_draft_reviews WHERE email_id=:eid",
 "SELECT state,reason FROM lanjing_generic_draft_reviews WHERE email_id=%(eid)s",("eid",))
CUSTOMER_STATUS=Statement("SELECT excluded,merged_into FROM customers WHERE id=:cid",
 "SELECT excluded,merged_into FROM customers WHERE id=%(cid)s",("cid",))
CLASSIFIED_CONTACT=Statement("SELECT * FROM contacts WHERE customer_id=:cid AND lower(trim(email))=:addr ORDER BY id LIMIT 1",
 'SELECT * FROM contacts WHERE customer_id=%(cid)s AND lower(trim(email))=%(addr)s ORDER BY id COLLATE "C" LIMIT 1',("cid","addr"))

# Preserve the original bounded intake order and exact ledger receipt match.
CARD_ROWS=Statement("""SELECT id,notes FROM crm_customer_intake
 WHERE customer_id=:cid AND status='created_hold'
 AND source IN ('external_agent','manual_quick','manual','business_card','crm_api','card_import')
 ORDER BY created_at,id LIMIT 8""",
 """SELECT id,notes FROM crm_customer_intake
 WHERE customer_id=%(cid)s AND status='created_hold'
 AND source IN ('external_agent','manual_quick','manual','business_card','crm_api','card_import')
 ORDER BY created_at COLLATE "C" NULLS FIRST,id COLLATE "C" LIMIT 8""",("cid",))
CARD_RECEIPT=Statement("""SELECT evidence_json FROM change_log WHERE entity='contacts'
 AND entity_id=:cid AND field='source' AND actor=:actor AND reason=:reason AND new_value=:source
 ORDER BY id DESC LIMIT 1""",
 """SELECT evidence_json FROM change_log WHERE entity='contacts'
 AND entity_id=%(cid)s AND field='source' AND actor=%(actor)s AND reason=%(reason)s AND new_value=%(source)s
 ORDER BY id DESC LIMIT 1""",("cid","actor","reason","source"))

# Real stage consumption, not a task label or queued/approved draft.
PURPOSE_TASK=Statement("SELECT task_type,customer_id,note FROM tasks WHERE id=:tid",
 "SELECT task_type,customer_id,note FROM tasks WHERE id=%(tid)s",("tid",))
CONFIRMED_SENDS=Statement("""SELECT id,sent_at,smtp_message_id FROM email_outbox
 WHERE customer_id=:cid AND status IN ('sent','sent_archive_failed')
 AND IFNULL(sent_at,'')<>'' AND TRIM(IFNULL(smtp_message_id,''))<>''
 ORDER BY sent_at,id""",
 """SELECT id,sent_at,smtp_message_id FROM email_outbox
 WHERE customer_id=%(cid)s AND status IN ('sent','sent_archive_failed')
 AND COALESCE(sent_at,'')<>'' AND TRIM(COALESCE(smtp_message_id,''))<>''
 ORDER BY sent_at COLLATE "C",id COLLATE "C" """,("cid",))
