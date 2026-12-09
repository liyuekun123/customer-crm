"""Explicit read-only evidence port, isolated PG only; never grants approval."""
import database_access as DB
from database_access import Statement

TABLES=frozenset(("crm_qev_verifications","crm_qev_api_audit","email_outbox",
    "email_inbound","email_bounces","email_temporary_delivery_failures","contacts",
    "crm_intake_trial_jobs","lanjing_generic_draft_reviews","customers","tasks","events","change_log","channel_accounts","crm_customer_intake","products","ai_reply_clarifications","email_reply_analysis","lanjing_company_configuration","lanjing_history_links","lanjing_country_release_audit","whatsapp_outbox","email_engagement_manifests","email_engagement_tokens"))

class EvidenceRepository:
    def __init__(self,conn,*,dialect=None,transactional=False):
        dialect=dialect or DB.db_dialect(conn)
        self.conn=conn
        self.dialect=dialect
        self.transactional=transactional
        self._p3_role=False
        if dialect=="postgresql":
            cached_role=getattr(conn,"_evidence_cached_non_p3_role",None)
            if cached_role:
                role=cached_role
            else:
                role=conn.execute("SELECT session_user::text").fetchone()[0]
                if role and not str(role).startswith("p3_"):
                    try:setattr(conn,"_evidence_cached_non_p3_role",str(role))
                    except (AttributeError,TypeError):pass
            self._p3_role=bool(role and str(role).startswith("p3_"))
            if self._p3_role:
                from postgres_rehearsal_adapter import require_transaction
                require_transaction(conn)
                expected="p3_approval_writer" if transactional else "p3_evidence_reader"
                if tuple(conn.execute("SELECT session_user::text,current_user::text").fetchone())!=(expected,expected):
                    raise PermissionError("Trusted isolated evidence role required")
                self._require_snapshot()
                if transactional:
                    conn.execute("SELECT lock_approval_evidence()")
                self.tables(TABLES)
        elif dialect!="sqlite":raise ValueError("Unsupported dialect")
    def _require_snapshot(self):
        if not self._p3_role:
            return
        from postgres_rehearsal_adapter import require_transaction
        require_transaction(self.conn)
        iso,ro=self.conn.execute("SELECT current_setting('transaction_isolation'),current_setting('transaction_read_only')").fetchone()
        if (iso,ro)!=(("read committed","off") if self.transactional else ("repeatable read","on")):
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
        if self._p3_role:
            present={r[0] for r in self.conn.execute("""SELECT c.relname FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n
                 ON n.oid=c.relnamespace WHERE n.nspname='p3_evidence' AND c.relkind='r'""")}
        else:
            present=getattr(self.conn,"_evidence_cached_public_tables",None)
            if present is None:
                present=frozenset(r[0] for r in self.conn.execute("""SELECT table_name FROM information_schema.tables
                     WHERE table_schema = ANY(current_schemas(false)) AND table_type='BASE TABLE'"""))
                try:setattr(self.conn,"_evidence_cached_public_tables",present)
                except (AttributeError,TypeError):pass
        # Missing migrated evidence tables must never weaken a gate.
        if not set(names)<=present:raise RuntimeError("Required PG evidence schema missing")
        return set(names)
    def available(self,table):
        if table not in TABLES:raise ValueError("Unknown evidence relation")
        if self.dialect=="sqlite":
            return self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone() is not None
        if not self._p3_role:
            return DB.table_exists(self.conn,table)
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
    def later_permanent_failure(self,addr,at):
        if self.available("email_bounces") and self.later_negative("email_bounces",addr,at):
            return True
        # A temporary DSN has its own finite cooldown. Also do not treat a
        # partial bounce of an unrelated CC as proof that the To failed.
        return bool(self.available("email_outbox") and self.execute(PERMANENT_OUTBOX,addr=addr,at=at).fetchone())

    def pending_signed_bounce(self,addr,cid=None):
        """Review-only evidence from the signed receiving mailbox, not an
        invented Message-ID match. Do not infer permanent nonexistence.
        SQLite production path; the isolated PG schema has no inbound review
        relation yet.
        """
        if self._p3_role:return None
        import json
        from datetime import datetime,timedelta
        if not DB.table_exists(self.conn,"email_account_inbound_review"):return None
        sql=DB.sql_for(
            self.conn,
            sqlite="""SELECT account_id,uid,reason,evidence_json
               FROM email_account_inbound_review WHERE stream='bounces' AND status='needs_review'
               AND reason IN ('no_original_message_id','original_message_not_unique_or_missing')
               AND instr(lower(evidence_json),?)>0""",
            pg="""SELECT account_id,uid,reason,evidence_json
               FROM email_account_inbound_review WHERE stream='bounces' AND status='needs_review'
               AND reason IN ('no_original_message_id','original_message_not_unique_or_missing')
               AND pg_catalog.strpos(lower(evidence_json),%s)>0""",
        )
        for row in self.conn.execute(sql,(addr,)):
            try:
                record=json.loads(row["evidence_json"])
                proof=record.get("_imap_receipt_proof") or {}
                if proof.get("verified") is not True or proof.get("version")!="m710-ed25519-imap-scan-v1":continue
                if record.get("kind")!="bounce":continue
                for item in record.get("bounces") or []:
                    if str(item.get("recipient") or "").strip().lower()!=addr or item.get("original_recipient_confirmed") is not True:continue
                    if item.get("original_message_id") or str(item.get("action") or "").lower()!="failed" or not str(item.get("status_code") or "").startswith("5."):continue
                    when=datetime.fromisoformat(str(item.get("bounced_at") or ""))
                    start=(when-timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
                    end=when.strftime("%Y-%m-%d %H:%M:%S")
                    # Require a unique actually submitted To address in the
                    # same owner mailbox before the DSN. This is only grounds
                    # to suspend use while reviewing, never to apply a bounce.
                    matches=self.conn.execute("""SELECT e.id,e.customer_id FROM email_outbox e
                        JOIN customers c ON c.id=e.customer_id
                        WHERE e.mailbox_account_id=?
                          AND c.owner_user_id=e.sales_owner_user_id
                          AND EXISTS (SELECT 1 FROM user_channel_bindings b WHERE b.account_id=e.mailbox_account_id AND b.user_id=e.sales_owner_user_id AND b.active=1 AND b.permission='owner')
                          AND lower(trim(e.to_addr))=? AND e.status IN ('sent','sent_archive_failed')
                          AND e.smtp_message_id IS NOT NULL AND e.sent_at BETWEEN ? AND ?""",
                        (row["account_id"],addr,start,end)).fetchall()
                    if len(matches)!=1 or (cid and matches[0]["customer_id"]!=cid):continue
                    if self.reply_after(addr,end):continue
                    return {"outbox_id":matches[0]["id"],"review_uid":row["uid"],"bounced_at":end}
            except (ValueError,TypeError,KeyError,AttributeError):continue
        return None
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
    def linked_official_contact(self,cid,contact):
        # The isolated PostgreSQL evidence schema does not yet include the
        # prospect source tables. Fail closed there, never query SQLite.
        if self.dialect!="sqlite" and not getattr(self.conn,"_is_pg_compat",False):return False
        import re
        import prospect_procurement_first_v3 as P
        if not P.table(self.conn,"prospect_contacts"):return False
        prospect=P.linked(self.conn,cid)
        if not prospect:return False
        addr=str(contact.get("email") or "").strip().lower()
        if not P.same_domain(addr.rpartition("@")[2],prospect["domain"]):return False
        for row in self.conn.execute("""SELECT id,source_type,source_url,source_text
            FROM prospect_contacts WHERE candidate_id=? AND verification_status='accepted'
            AND lower(trim(email))=?""",(prospect["id"],addr)):
            r=dict(row)
            marker=f"Prospect {prospect['id']} / contact {r['id']} /"
            if marker not in str(contact.get("notes") or ""):continue
            if not str(r.get("source_type") or "").startswith("company_"):continue
            if not P.same_domain(r.get("source_url"),prospect["domain"]):continue
            if re.search(r"(?<![\w@.+-])"+re.escape(addr)+r"(?![\w@.-])",
                         str(r.get("source_text") or ""),re.I):
                return True
        return False
    def sent_reconciliation_audit(self,eid):
        return self.execute(SENT_RECONCILIATION_AUDIT,eid=eid).fetchall()
    def parent_rows(self,mid,cid):return self.execute(PARENTS,mid=mid,cid=cid).fetchall()
    def inbound_parent(self,eid):return self.execute(INBOUND,eid=eid).fetchone()
    def inbound_replies(self,cid,addr):return self.execute(INBOUND_REPLIES,cid=cid,addr=addr).fetchall()
    def recipient_contacts(self,cid,addr):return self.execute(RECIPIENT_CONTACTS,cid=cid,addr=addr).fetchall()
    def customer_policy(self,cid):return self.execute(CUSTOMER_POLICY,cid=cid).fetchone()
    def product_rows(self):return self.execute(PRODUCT_ROWS).fetchall()
    def latest_clarification(self,iid):return self.execute(CLARIFICATION,iid=iid).fetchone()
    def reply_analysis(self,iid):return self.execute(REPLY_ANALYSIS,iid=iid).fetchone()
    def company_sender(self):return self.execute(COMPANY_SENDER).fetchone()
    def history_customer(self,cid):return self.execute(HISTORY_CUSTOMER,cid=cid).fetchone()
    def history_link(self,cid):return self.execute(HISTORY_LINK,cid=cid).fetchone()
    def country_release(self,cid,version):return self.execute(COUNTRY_RELEASE,cid=cid,version=version).fetchone()
    def has_touch(self,cid):return any(self.execute(stmt,cid=cid).fetchone() for stmt in TOUCH)
    def tracking_manifest(self,eid):return self.execute(TRACKING_MANIFEST,eid=eid).fetchone()
    def active_tracking_manifest(self,eid):return self.execute(ACTIVE_TRACKING_MANIFEST,eid=eid).fetchone()
    def schedule_edits(self,eid):return self.execute(SCHEDULE_EDITS,eid=eid).fetchall()

    def tracking_tokens(self,eid):return self.execute(TRACKING_TOKENS,eid=eid).fetchall()
    def any_tracking_token(self,eid):return self.execute(ANY_TRACKING_TOKEN,eid=eid).fetchone()
    def attachment_events(self):return self.execute(ATTACHMENT_EVENTS).fetchall()
    def linked_contact(self,contact):return self.execute(LINKED_CONTACT,contact=contact).fetchone()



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


QEV=Statement("SELECT * FROM crm_qev_verifications WHERE email=:addr",
    "SELECT * FROM crm_qev_verifications WHERE translate(email,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')=translate(%(addr)s,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')",("addr",))
TEMPORARY=Statement("SELECT status_code,occurred_at,outbox_id FROM email_temporary_delivery_failures WHERE recipient=:addr ORDER BY occurred_at DESC,id DESC LIMIT 1",
 "SELECT status_code,occurred_at,outbox_id FROM email_temporary_delivery_failures WHERE recipient=%(addr)s ORDER BY occurred_at DESC NULLS LAST,id DESC LIMIT 1",("addr",))
REPLY_AFTER=Statement("SELECT 1 FROM email_inbound WHERE lower(trim(from_addr))=:addr AND kind='reply' AND match_status='applied' AND received_at_bj>:at LIMIT 1",
 "SELECT 1 FROM email_inbound WHERE lower(trim(from_addr))=%(addr)s AND kind='reply' AND match_status='applied' AND received_at_bj>%(at)s LIMIT 1",("addr","at"))
SENT=Statement("""SELECT id,sent_at,delivery_status FROM email_outbox WHERE lower(trim(to_addr))=:addr AND status='sent'
 AND sent_at IS NOT NULL AND trim(COALESCE(smtp_message_id,''))<>''
 AND (delivery_status='provider_delivered_correlated' OR (smtp_status='sent' AND delivery_status='smtp_accepted_all')) AND last_bounce_at IS NULL ORDER BY sent_at DESC LIMIT 1""",
 """SELECT id,sent_at,delivery_status FROM email_outbox WHERE lower(trim(to_addr))=%(addr)s AND status='sent'
 AND sent_at IS NOT NULL AND trim(COALESCE(smtp_message_id,''))<>''
 AND (delivery_status='provider_delivered_correlated' OR (smtp_status='sent' AND delivery_status='smtp_accepted_all')) AND last_bounce_at IS NULL ORDER BY sent_at DESC LIMIT 1""",("addr",))
SENT_CUST=Statement(SENT.sqlite.replace(" ORDER BY"," AND customer_id=:cid ORDER BY"),SENT.postgres_candidate.replace(" ORDER BY"," AND customer_id=%(cid)s ORDER BY"),("addr","cid"))
REPLY=Statement("""SELECT id,received_at_bj FROM email_inbound WHERE lower(trim(from_addr))=:addr AND kind='reply' AND match_status='applied'
 AND received_at_bj IS NOT NULL AND trim(COALESCE(message_id,''))<>'' AND ai_ignored_at IS NULL ORDER BY received_at_bj DESC LIMIT 1""",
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
PERMANENT_OUTBOX=Statement(
 "SELECT 1 FROM email_outbox WHERE lower(trim(to_addr))=:addr AND last_bounce_at>=:at AND delivery_status IN ('bounced','sender_domain_blocklisted') LIMIT 1",
 "SELECT 1 FROM email_outbox WHERE lower(trim(to_addr))=%(addr)s AND last_bounce_at>=%(at)s AND delivery_status IN ('bounced','sender_domain_blocklisted') LIMIT 1",("addr","at"))
CONTACTS={}
for cid in (False,True):
    for contact in (False,True):
        CONTACTS[(cid,contact)]=Statement(
            "SELECT * FROM contacts WHERE lower(trim(email))=:addr"+(" AND customer_id=:cid" if cid else "")+(" AND id=:contact" if contact else ""),
            "SELECT * FROM contacts WHERE lower(trim(email))=%(addr)s"+(" AND customer_id=%(cid)s" if cid else "")+(" AND id=%(contact)s" if contact else ""),
            ("addr",)+(("cid",) if cid else ())+(("contact",) if contact else ()))
CONTACT_REPLY=Statement("SELECT 1 FROM email_inbound WHERE customer_id=:cid AND lower(trim(from_addr))=:addr AND kind='reply' AND match_status='applied' AND received_at_bj IS NOT NULL LIMIT 1",
 "SELECT 1 FROM email_inbound WHERE customer_id=%(cid)s AND lower(trim(from_addr))=%(addr)s AND kind='reply' AND match_status='applied' AND received_at_bj IS NOT NULL LIMIT 1",("cid","addr"))
SENT_RECONCILIATION_AUDIT=Statement(
 """SELECT field,actor,new_value,evidence_json FROM change_log WHERE entity='email_outbox' AND entity_id=:eid AND
 ((field='provider_delivery_reconciliation' AND actor='hostinger_owner_log_reconciler' AND new_value='provider_delivered_correlated') OR
 (field='archive_status' AND actor='sent_archive_recovery' AND new_value='archived'))""",
 """SELECT field,actor,new_value,evidence_json FROM change_log WHERE entity='email_outbox' AND entity_id=%(eid)s AND
 ((field='provider_delivery_reconciliation' AND actor='hostinger_owner_log_reconciler' AND new_value='provider_delivered_correlated') OR
 (field='archive_status' AND actor='sent_archive_recovery' AND new_value='archived'))""",("eid",))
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
 AND COALESCE(sent_at,'')<>'' AND TRIM(COALESCE(smtp_message_id,''))<>''
 ORDER BY sent_at,id""",
 """SELECT id,sent_at,smtp_message_id FROM email_outbox
 WHERE customer_id=%(cid)s AND status IN ('sent','sent_archive_failed')
 AND COALESCE(sent_at,'')<>'' AND TRIM(COALESCE(smtp_message_id,''))<>''
 ORDER BY sent_at COLLATE "C",id COLLATE "C" """,("cid",))

INBOUND_REPLIES=Statement("""SELECT * FROM email_inbound WHERE customer_id=:cid AND lower(trim(from_addr))=:addr
 AND kind='reply' AND match_status='applied'""",
 """SELECT * FROM email_inbound WHERE customer_id=%(cid)s AND lower(trim(from_addr))=%(addr)s
 AND kind='reply' AND match_status='applied'""",("cid","addr"))
RECIPIENT_CONTACTS=Statement("SELECT * FROM contacts WHERE customer_id=:cid AND lower(trim(email))=:addr",
 "SELECT * FROM contacts WHERE customer_id=%(cid)s AND lower(trim(email))=%(addr)s",("cid","addr"))
_POLICY_FIELDS="id,country,excluded,exclude_reason,merged_into,status,lifecycle_source,lifecycle_state,owner_user_id,source_primary,stop_reason,stop_note"
CUSTOMER_POLICY=Statement("SELECT "+_POLICY_FIELDS+" FROM customers WHERE id=:cid",
 "SELECT "+_POLICY_FIELDS+" FROM customers WHERE id=%(cid)s",("cid",))

PRODUCT_ROWS=Statement("SELECT code,name,cas,category,applications,aliases,source FROM products ORDER BY category,code",
 'SELECT code,name,cas,category,applications,aliases,source FROM products ORDER BY category COLLATE "C" NULLS FIRST,code COLLATE "C" NULLS FIRST',())
CLARIFICATION=Statement("SELECT * FROM ai_reply_clarifications WHERE inbound_id=:iid ORDER BY round DESC LIMIT 1",
 "SELECT * FROM ai_reply_clarifications WHERE inbound_id=%(iid)s ORDER BY round DESC NULLS LAST LIMIT 1",("iid",))
REPLY_ANALYSIS=Statement("SELECT requested_products_json FROM email_reply_analysis WHERE inbound_id=:iid",
 "SELECT requested_products_json FROM email_reply_analysis WHERE inbound_id=%(iid)s",("iid",))
COMPANY_SENDER=Statement("SELECT sender_email FROM lanjing_company_configuration WHERE company_id='LANJING'",
 "SELECT sender_email FROM lanjing_company_configuration WHERE company_id='LANJING'",())
HISTORY_CUSTOMER=Statement("SELECT * FROM customers WHERE id=:cid","SELECT * FROM customers WHERE id=%(cid)s",("cid",))
HISTORY_LINK=Statement("SELECT legacy_customer_id FROM lanjing_history_links WHERE lanjing_customer_id=:cid",
 "SELECT legacy_customer_id FROM lanjing_history_links WHERE lanjing_customer_id=%(cid)s",("cid",))
COUNTRY_RELEASE=Statement("SELECT 1 FROM lanjing_country_release_audit WHERE customer_id=:cid AND release_policy=:version LIMIT 1",
 "SELECT 1 FROM lanjing_country_release_audit WHERE customer_id=%(cid)s AND release_policy=%(version)s LIMIT 1",("cid","version"))
TOUCH=tuple(Statement("SELECT 1 FROM "+table+" WHERE customer_id=:cid AND "+clause+" LIMIT 1",
 "SELECT 1 FROM "+table+" WHERE customer_id=%(cid)s AND "+clause+" LIMIT 1",("cid",))
 for table,clause in (
 ("events","direction IN ('out','outbound')"),
 ("email_outbox","(sent_at IS NOT NULL OR smtp_message_id IS NOT NULL OR status IN ('sent','sent_archive_failed'))"),
 ("whatsapp_outbox","(sent_event_id IS NOT NULL OR extension_status='sent' OR status='sent')")))

TRACKING_MANIFEST=Statement("SELECT rendered_hash,enabled,revoked_at_utc FROM email_engagement_manifests WHERE email_id=:eid",
 "SELECT rendered_hash,enabled,revoked_at_utc FROM email_engagement_manifests WHERE email_id=%(eid)s",("eid",))
TRACKING_TOKENS=Statement("SELECT token_hash,kind FROM email_engagement_tokens WHERE email_id=:eid AND revoked_at_utc IS NULL",
 "SELECT token_hash,kind FROM email_engagement_tokens WHERE email_id=%(eid)s AND revoked_at_utc IS NULL",("eid",))
ANY_TRACKING_TOKEN=Statement("SELECT 1 FROM email_engagement_tokens WHERE email_id=:eid",
 "SELECT 1 FROM email_engagement_tokens WHERE email_id=%(eid)s",("eid",))
LINKED_CONTACT=Statement("SELECT * FROM contacts WHERE id=:contact","SELECT * FROM contacts WHERE id=%(contact)s",("contact",))

ATTACHMENT_EVENTS=Statement("SELECT attachments FROM events WHERE COALESCE(attachments,'')<>''",
 "SELECT attachments FROM events WHERE COALESCE(attachments,'')<>''",())

ACTIVE_TRACKING_MANIFEST=Statement(
 "SELECT rendered_hash,customer_id,contact_id,sender_user_id,enabled,revoked_at_utc FROM email_engagement_manifests WHERE email_id=:eid",
 "SELECT rendered_hash,customer_id,contact_id,sender_user_id,enabled,revoked_at_utc FROM email_engagement_manifests WHERE email_id=%(eid)s",("eid",))
# change_log.id is INTEGER PRIMARY KEY, hence the original SQLite rowid.
SCHEDULE_EDITS=Statement(
 "SELECT old_value,new_value FROM change_log WHERE entity='email_outbox' AND entity_id=:eid AND field='send_at_beijing' ORDER BY rowid DESC LIMIT 32",
 "SELECT old_value,new_value FROM change_log WHERE entity='email_outbox' AND entity_id=%(eid)s AND field='send_at_beijing' ORDER BY id DESC LIMIT 32",("eid",))
