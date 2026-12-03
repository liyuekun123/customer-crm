"""Original final approval checks for a fresh recovery draft in its write transaction."""
from postgres_qev_gate import RecoverySwapEvidence
from postgres_recovery_history import HistoryPort,IsolatedKnowledge
from postgres_commercial_context import ContextPort
from postgres_recovery_draft_preflight import RecoverySwapPort,GRANTS as BASE
import lanjing_initial_outreach_service as FIRST
import email_outbox_service as EOS

READS={"customers":"source_primary,stop_reason,stop_note,lifecycle_state",
       "whatsapp_outbox":"customer_id,sent_event_id,extension_status,status",
       "events":"customer_id,direction",
       "email_outbox":"customer_id,sent_at,smtp_message_id,status"}

class FinalEvidence(RecoverySwapEvidence):
    dialect="postgresql"

    def __init__(self,port):
        if type(port) is not RecoverySwapPort:raise PermissionError("Recovery swap required")
        super().__init__(port.conn)
        self.port=port
        self.history=HistoryPort(port)
        self.context=ContextPort(port.conn,base=port)
    def company_sender(self):return self.history.company_sender()
    def history_customer(self,cid):
        return self.port._read("SELECT "+",".join(dict.fromkeys((BASE["customers"]+","+READS["customers"]).split(",")))+" FROM customers WHERE id=%s",cid).fetchone()
    def history_link(self,cid):return self.history.history_link(cid)
    def country_release(self,cid,version):return self.history.country_release(cid,version)
    def recipient_contacts(self,cid,addr):
        return self.port._read("SELECT "+BASE["contacts"]+" FROM contacts WHERE customer_id=%s AND lower(trim(email))=%s",cid,addr).fetchall()
    def product_rows(self):return self.context.product_rows()
    def has_touch(self,cid):
        return any(self.port._read(sql,cid).fetchone() for sql in (
            "SELECT 1 FROM events WHERE customer_id=%s AND direction IN ('out','outbound') LIMIT 1",
            "SELECT 1 FROM email_outbox WHERE customer_id=%s AND (sent_at IS NOT NULL OR smtp_message_id IS NOT NULL OR status IN ('sent','sent_archive_failed')) LIMIT 1",
            "SELECT 1 FROM whatsapp_outbox WHERE customer_id=%s AND (sent_event_id IS NOT NULL OR extension_status='sent' OR status='sent') LIMIT 1"))
    # Original approval checks only need these for reply/manual exceptions.
    # Never grant those exceptions to a fresh recovery draft.
    def inbound_parent(self,*args):raise PermissionError("Recovery cannot inherit inbound thread")
    def parent_rows(self,*args):raise PermissionError("Recovery cannot inherit outbound thread")
    def editor_origin(self,*args):raise PermissionError("Recovery cannot inherit manual origin")

class Rejected(RuntimeError):
    def __init__(self,reasons,*,outcome="approval_policy"):
        self.outcome=outcome
        self.reasons=tuple(dict.fromkeys(reasons))
        super().__init__("recovery_final_business_review_rejected")

def review(port,row,*,knowledge,provider_mode=None):
    if type(knowledge) is not IsolatedKnowledge:raise PermissionError("Explicit isolated archive required")
    if any(row.get(k) for k in ("in_reply_to","reply_to_inbound_id","sent_at","smtp_message_id")) or row.get("references_json") not in (None,"","[]"):
        raise Rejected(["recovery_new_thread_required"])
    store=FinalEvidence(port)
    # Use original technical check's provider classification for the review
    # only. Persisted rehearsal rows and audit remain explicitly synthetic.
    checked=dict(row)
    if provider_mode in ("codex","http","antigravity"):checked["ai_provider"]=provider_mode
    errors=(FIRST.approval_errors(port.conn,checked,repository=store,knowledge=knowledge)
        +EOS.outbound_closing_errors(checked,conn=port.conn,identity_repository=port.identity_store)
        +EOS.mandatory_ai_source_errors(checked,port.conn,repository=store))
    if errors:raise Rejected(errors)
