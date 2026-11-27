"""Owner's 2026-11-26 objective route policy; isolated DB, no real Provider/SMTP."""
import sqlite3
import unittest
from unittest.mock import Mock, patch
import db
import sales_recipient_policy as S
import email_followup_service as F
import ai_writing_first_touch_adapter as FIRST
import ai_writing_correspondence_adapter as CORR
import ai_writing_rewrite_adapter as REWRITE
import ai_sales_draft_service as SALES
import lanjing_held_review_policy as HELD

class SalesRecipientPolicyTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        db.init_db(self.c)
        self.addCleanup(self.c.close)
        self.c.execute("INSERT INTO customers(id,name,domain,status) VALUES('CUS-T','Synthetic Polymer','example.test','已发邮件')")
        self.c.execute("""INSERT INTO contacts(id,customer_id,email,verify_result,email_mx,verified_at)
            VALUES('CON-T','CUS-T','sales@example.test','通过',1,'2026-11-01')""")
        self.row={"id":"EML-T","customer_id":"CUS-T","contact_id":"CON-T","to_addr":"sales@example.test",
            "in_reply_to":"<parent@example.test>"}
    def test_sales_aliases_and_documented_sales_purpose(self):
        for local in ("sales","export","marketing","poinquiry","sales-team","sales01","sales.inquiry"):
            self.assertTrue(S.sales_address(self.c,"CUS-T",local+"@example.test"))
        self.c.execute("UPDATE contacts SET email='contact@example.test',role='Product Sales Inquiries' WHERE id='CON-T'")
        self.assertTrue(S.sales_address(self.c,"CUS-T","contact@example.test"))
        self.assertFalse(S.sales_address(self.c,"CUS-T","buyer@example.test"))
    def test_outbound_thread_no_exemption(self):
        self.assertTrue(S.errors(self.c,self.row))
        self.c.execute("""INSERT INTO email_outbox(id,customer_id,contact_id,to_addr,status,
            approval_status,smtp_message_id,sent_at) VALUES
            ('EML-OLD','CUS-T','CON-T','sales@example.test','sent','approved','<parent@example.test>','2026-11-01')""")
        self.assertEqual(F._pick_contact(self.c,"CUS-T",preserve_sent_thread=True),(None,S.REASON))
        self.assertTrue(S.errors(self.c,self.row))
    def test_real_inbound_exact_address_and_thread_only(self):
        self.c.execute("""INSERT INTO email_inbound(id,imap_folder,imap_uid,customer_id,contact_id,
            from_addr,message_id,received_at_bj,kind,match_status,body_text)
            VALUES('INB-T','INBOX','1','CUS-T','CON-T','sales@example.test','<parent@example.test>',
            '2026-11-25 12:00','reply','applied','Please send a quotation.')""")
        draft={**self.row,"reply_to_inbound_id":"INB-T"}
        self.assertEqual(S.errors(self.c,draft),[])
        for update in ({"in_reply_to":"<wrong@example.test>"},{"customer_id":"CUS-OTHER"},
                       {"to_addr":"export@example.test"},{"mailbox_account_id":"mail_other"}):
            self.assertTrue(S.errors(self.c,{**draft,**update}))
        self.c.execute("UPDATE email_inbound SET kind='auto_reply' WHERE id='INB-T'")
        self.assertTrue(S.errors(self.c,draft))
        self.c.execute("UPDATE email_inbound SET kind='reply',match_status='unmatched' WHERE id='INB-T'")
        self.assertTrue(S.errors(self.c,draft))
    def test_pre_provider_all_proactive_adapters(self):
        call=Mock(side_effect=AssertionError("provider must not run"))
        contact=dict(self.c.execute("SELECT * FROM contacts WHERE id='CON-T'").fetchone())
        customer={"id":"CUS-T"}
        with self.assertRaisesRegex(SALES.WriterError,S.REASON):
            FIRST.generate(self.c,customer,contact,{},legacy_provider=call)
        with self.assertRaisesRegex(SALES.WriterError,S.REASON):
            CORR.generate(self.c,"CUS-T","CON-T",{},lane="followup",legacy_provider=call)
        with self.assertRaisesRegex(SALES.WriterError,S.REASON):
            REWRITE.generate(self.c,self.row,customer,contact,"usr_alex",{},parent={},legacy_provider=call)
        call.assert_not_called()
    def test_pending_hold_preserves_thread_and_is_idempotent(self):
        self.c.execute("""INSERT INTO email_outbox(id,customer_id,contact_id,to_addr,status,
            approval_status,in_reply_to,content_hash,body_text) VALUES
            ('EML-T','CUS-T','CON-T','sales@example.test','awaiting_approval','awaiting_approval',
            '<parent@example.test>','hash','Preserve historical draft.')""")
        r=S.reconcile_proactive_pending(self.c)
        self.assertEqual(r["held"],["EML-T"])
        e=dict(self.c.execute("SELECT * FROM email_outbox WHERE id='EML-T'").fetchone())
        self.assertEqual(e["in_reply_to"],"<parent@example.test>")
        self.assertEqual(e["content_hash"],"hash")
        self.assertEqual(e["body_text"],"Preserve historical draft.")
        self.assertTrue(e["review_held_at"])
        self.assertFalse(HELD.manual_resume_allowed(self.c,"EML-T"))
        self.assertEqual(S.reconcile_proactive_pending(self.c)["held"],[])
    def test_scheduled_row_is_reported_not_rewritten(self):
        self.c.execute("""INSERT INTO email_outbox(id,customer_id,contact_id,to_addr,status,
            approval_status,content_hash) VALUES
            ('EML-T','CUS-T','CON-T','sales@example.test','scheduled','approved','hash')""")
        r=S.reconcile_proactive_pending(self.c)
        self.assertEqual(r["protected"],["EML-T"])
        self.assertTrue(S.errors(self.c,dict(self.c.execute("SELECT * FROM email_outbox WHERE id='EML-T'").fetchone())))
    def test_named_and_info_unchanged(self):
        for addr in ("info@example.test","buyer@example.test","jane.smith@example.test"):
            self.assertEqual(S.errors(self.c,{**self.row,"to_addr":addr}),[])

    def test_inbound_rewrite_can_reach_writer(self):
        self.c.execute("""INSERT INTO email_inbound(id,imap_folder,imap_uid,customer_id,contact_id,
            from_addr,message_id,received_at_bj,kind,match_status,body_text)
            VALUES('INB-T','INBOX','2','CUS-T','CON-T','sales@example.test','<parent@example.test>',
            '2026-11-25 12:00','reply','applied','Please send a quotation.')""")
        original={**self.row,"reply_to_inbound_id":"INB-T"}
        contact=dict(self.c.execute("SELECT * FROM contacts WHERE id='CON-T'").fetchone())
        provider=Mock(return_value={"suggested_body":"Thank you for your request."})
        with patch.object(REWRITE.FLAGS,"mode",return_value="legacy"):
            result=REWRITE.generate(self.c,original,{"id":"CUS-T"},contact,"usr_alex",{},
                                     parent={},legacy_provider=provider)
        self.assertEqual(result["suggested_body"],"Thank you for your request.")
        provider.assert_called_once()
