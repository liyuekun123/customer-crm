"""Synthetic V3 quotation-followup flow, legacy Alex provenance and quality."""
import os
import tempfile
import unittest
from unittest.mock import patch
import db
import ai_mailbox_history_scope as HISTORY
import ai_commercial_context_service as CONTEXT
import ai_followup_commercial_quality as QUALITY
import ai_writing_correspondence_adapter as CORRESP
import email_followup_service as EFS
import email_ai_provider as AIP


class V3QuoteFollowupAcceptance(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix="v3-quote-acceptance-",suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.addCleanup(lambda:os.path.exists(self.path) and os.unlink(self.path))
        self.conn=db.get_conn(self.path)
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.conn.execute("""INSERT INTO customers
          (id,name,domain,country,status,owner_user_id,created_at,updated_at)
          VALUES('CUS-SYN','Fictional Additives Buyer','fictional.invalid',
          'Italy','已回复','usr_alex','2026-10-20','2026-10-20')""")
        self.conn.execute("""INSERT INTO contacts
          (id,customer_id,name,role,email,is_primary,is_do_not_send)
          VALUES('CON-SYN','CUS-SYN','Anita Example','Buyer',
          'anita@fictional.invalid',1,0)""")
        self.conn.execute("""INSERT OR IGNORE INTO products
          (code,name,category,source) VALUES
          ('AO-168','AO-168','antioxidant','synthetic')""")
        self.conn.execute("""INSERT INTO sales_opportunities
          (id,customer_id,title,stage,product_codes_json,created_at,updated_at)
          VALUES('OPP-SYN','CUS-SYN','Synthetic AO quotation',
          'quote_sample','["AO-168"]','2026-10-26','2026-10-26')""")
        self.conn.execute("""INSERT INTO events
          (id,customer_id,channel,direction,event_type,subject,body,
          occurred_at_bj,created_at)
          VALUES('EVT-SENT','CUS-SYN','email','out','跟进',
          'Re: Synthetic quotation','AO-168 price offer',
          '2026-10-26 17:40:13','2026-10-26')""")
        self.conn.execute("""INSERT INTO events
          (id,customer_id,channel,direction,event_type,subject,body,
          occurred_at_bj,created_at)
          VALUES('EVT-IN','CUS-SYN','email','in','客户回复',
          'Re: Synthetic quotation',
          'We already have a consolidated supplier but could consider an alternative. Purchasing is involved.',
          '2026-10-23 21:03:46','2026-10-23')""")
        self.conn.execute("""INSERT INTO email_outbox
          (id,customer_id,contact_id,crm_event_id,to_addr,subject,body_text,
          status,approval_status,ai_provider,mailbox_account_id,
          sales_owner_user_id,smtp_status,delivery_status,archive_status,
          email_mcp_msgid,smtp_message_id,sent_at,created_at,updated_at)
          VALUES('EML-SYN','CUS-SYN','CON-SYN','EVT-SENT',
          'anita@fictional.invalid','Re: Synthetic quotation',
          'Dear Anita, quotation sent for AO-168 on October 26.',
          'sent','approved','mock',NULL,'usr_alex','sent',
          'smtp_accepted_all','archived','mcp-syn',
          '<synthetic-unique-1@lanjingchemical.com>',
          '2026-10-26 17:40:13','2026-10-26','2026-10-26')""")
        self.conn.execute("""INSERT INTO email_inbound
          (id,imap_folder,imap_uidvalidity,imap_uid,from_addr,
          subject,body_text,received_at_bj,kind,match_status,
          customer_id,contact_id,outbox_id,event_id,mailbox_account_id)
          VALUES('INB-SYN','INBOX','test','syn-1','anita@fictional.invalid',
          'Re: Synthetic quotation',
          'We already have a consolidated supplier but could consider an alternative. Purchasing is involved.',
          '2026-10-23 21:03:46','reply','applied',
          'CUS-SYN','CON-SYN','EML-SYN','EVT-IN',NULL)""")
        self.conn.execute("""INSERT INTO quotes
          (id,customer_id,event_id,opportunity_id,product_code,product_name,
          created_at) VALUES('QUO-SYN','CUS-SYN','EVT-SENT','OPP-SYN',
          'AO-168','AO-168 powder','2026-10-26 17:40:13')""")
        self.conn.execute("""INSERT INTO tasks
          (id,customer_id,opportunity_id,task_type,kind,status,action,
          due_date,created_at,updated_at)
          VALUES('TSK-SYN','CUS-SYN','OPP-SYN',
          'opportunity_follow_quote_sample','follow_up','open',
          'Review real sent quotation','2026-10-29 10:00:00',
          '2026-10-26','2026-10-26')""")
        self.conn.commit()
        self.alex=patch(
            "multi_sales_sent_parent_proof.verified_current_alex_account",
            side_effect=lambda conn,user,acct:user=="usr_alex" and acct=="mail_synth")
        self.alex.start()
        self.addCleanup(self.alex.stop)

    def context(self):
        with patch.object(HISTORY,"owner_account",return_value="mail_synth"):
            return CONTEXT.build(self.conn,"CUS-SYN",contact_id="CON-SYN",
                owner_user_id="usr_alex",stage="followup",
                as_of="2026-11-20T16:00:00+08:00")

    def test_proven_legacy_smtp_and_original_buyer_reply_survive(self):
        history=HISTORY.scoped_history(self.conn,"CUS-SYN","usr_alex","mail_synth")
        self.assertEqual(len(history["sent"]),1)
        self.assertEqual(len(history["inbound"]),1)
        self.assertEqual(len(history["event_ids"]),2)
        quote=EFS._confirmed_quotation_reference(
            self.conn,"CUS-SYN","OPP-SYN","mail_synth")
        self.assertEqual(quote["sent_at_beijing"],"2026-10-26 17:40:13")
        self.assertEqual(quote["product_codes"],["AO-168"])
        c=self.context()
        self.assertTrue(c.correspondence["has_matched_buyer_reply"])
        self.assertEqual(len(c.correspondence["quote_history"]),1)
        self.assertTrue(any(x.statement_kind=="buyer_fact" and
            x.source_ref=="email_inbound:INB-SYN" for x in c.evidence))

    def test_no_legacy_history_leak_to_another_employee(self):
        iris=HISTORY.scoped_history(self.conn,"CUS-SYN","usr_iris","mail_iris")
        self.assertFalse(iris["sent"])
        self.assertFalse(iris["inbound"])
        self.assertIsNone(EFS._confirmed_quotation_reference(
            self.conn,"CUS-SYN","OPP-SYN","mail_iris"))
        # An explicit wrong owner is never entitled to a CommercialContext.
        with self.assertRaises(PermissionError):
            CONTEXT.build(self.conn,"CUS-SYN",contact_id="CON-SYN",
                owner_user_id="usr_iris",stage="followup",
                as_of="2026-11-20T16:00:00+08:00")

    def test_unproven_or_unlinked_history_is_not_promoted(self):
        self.conn.execute(
            "UPDATE email_outbox SET delivery_status='delivery_unknown' "
            "WHERE id='EML-SYN'")
        scoped=HISTORY.scoped_history(
            self.conn,"CUS-SYN","usr_alex","mail_synth")
        self.assertFalse(scoped["sent"])
        self.assertFalse(scoped["inbound"])
        self.assertIsNone(EFS._confirmed_quotation_reference(
            self.conn,"CUS-SYN","OPP-SYN","mail_synth"))

    def test_generic_quote_followup_is_softly_detected(self):
        from types import SimpleNamespace
        c=self.context()
        generic=SimpleNamespace(body=(
            "Dear Anita, Have you reviewed our previous quotation? "
            "Any upcoming purchasing plans?"))
        review=QUALITY.assess(c,generic)
        self.assertTrue(review["revision_needed"])
        self.assertIn("quote_followup_generic",review["notes"][0])
        personal=SimpleNamespace(body=(
            "Dear Anita, Following our October 26 AO-168 quotation, "
            "could you share the purchasing team's feedback? "
            "We can update our offer if needed."))
        self.assertFalse(QUALITY.assess(c,personal)["revision_needed"])

    def test_thread_quote_is_not_counted_as_new_writing(self):
        from types import SimpleNamespace
        c=self.context()
        draft=SimpleNamespace(body=(
            "Dear Anita, have you reviewed the previous quotation?\n"
            "------------------ Original Message ------------------\n"
            "Date: 2026-10-26\n> AO-168 price and validity\n"))
        self.assertTrue(QUALITY.assess(c,draft)["revision_needed"])

    def test_v3_rewrites_once_without_fixed_grade_count_or_any_write(self):
        c_before=self.conn.total_changes
        seen=[]
        def provider(payload):
            seen.append(payload)
            return {
                "suggested_subject":"Re: Synthetic quotation",
                "suggested_body":(
                    "Dear Anita, Have you reviewed our previous quotation?"
                    if len(seen)==1 else
                    "Dear Anita, Following our October 26 quotation for AO-168, "
                    "we understand you have an established supplier. "
                    "Could you share purchasing's thoughts on our offer? "
                    "We can update our offer if the grade is still of interest."),
                "focus_products":["AO-168"],"risk_flags":[],"confidence":0.9,
                "_provider_audit":{"result_receipt_id":"synthetic-"+str(len(seen))}
            }
        with patch.dict(os.environ,{"AI_WRITING_PIPELINE_MODES":
                                  '{"followup":"v3"}'}), \
             patch.object(HISTORY,"owner_account",return_value="mail_synth"):
            trace={}
            result=CORRESP.generate(
                self.conn,"CUS-SYN","CON-SYN",
                {"confirmed_quotation_reference":{
                    "sent_outbox_id":"EML-SYN","sent_at_beijing":"2026-10-26 17:40:13",
                    "product_codes":["AO-168"]}},
                lane="followup",legacy_provider=provider,
                trace=trace,thread_subject="Re: Synthetic quotation")
        self.assertEqual(len(seen),2)
        self.assertIn("commercial_quality_revision",seen[1])
        self.assertEqual(trace["three_layer_quality_rewrite"],"accepted")
        self.assertIn("October 26",result["suggested_body"])
        self.assertIn("AO-168",result["suggested_body"])
        self.assertEqual(self.conn.total_changes,c_before)

    def test_normal_task_writer_uses_v3_bridge_not_direct_legacy_provider(self):
        contact=dict(self.conn.execute(
            "SELECT * FROM contacts WHERE id='CON-SYN'").fetchone())
        canned={"suggested_subject":"Re: Synthetic quotation",
                "suggested_body":"Dear Anita, October 26 AO-168 quotation feedback?",
                "focus_products":["AO-168"],"risk_flags":[],"confidence":0.9}
        with patch.object(EFS,"_block_reason",
                 return_value=(None,"2026-11-20 10:00:00",contact)), \
             patch.object(EFS,"_linked_outbound_thread_parent",return_value=None), \
             patch.object(CORRESP,"generate",return_value=canned) as bridge, \
             patch.object(AIP,"generate_followup",
                          side_effect=AssertionError("direct legacy bypass")):
            EFS.generate_for_task(self.conn,"TSK-SYN",create_draft=False)
        self.assertEqual(bridge.call_count,1)
        self.assertEqual(bridge.call_args.kwargs["lane"],"followup")

    def test_trial_and_negotiation_not_forced_to_quote_template(self):
        from types import SimpleNamespace
        for stage in ("trial","negotiating"):
            self.conn.execute(
                "UPDATE sales_opportunities SET stage=? WHERE id='OPP-SYN'",
                (stage,))
            c=self.context()
            notes=QUALITY.assess(c,SimpleNamespace(
                body="Could you let us know your test feedback and next steps?"))
            self.assertFalse(notes["revision_needed"])


    def test_expired_price_is_never_claimed_still_valid(self):
        import ai_sales_draft_service as SALES
        import ai_draft_integrity_service as REVIEW
        c=self.context()
        def check(body):
            draft=SALES.write(c,provider=lambda _: {
                "suggested_subject":"Re: Synthetic quotation",
                "suggested_body":body,"focus_products":["AO-168"]})
            return REVIEW.review(c,draft)
        unsafe=check("Dear Anita, Our previous quotation is still valid.")
        self.assertIn("unverified_historical_quote_still_valid",
                      unsafe.hard_errors)
        question=check("Dear Anita, Could you confirm whether our previous quotation remains valid?")
        self.assertNotIn("unverified_historical_quote_still_valid",
                         question.hard_errors)
        safe=check("Dear Anita, I can update our offer if AO-168 is still of interest.")
        self.assertNotIn("unverified_historical_quote_still_valid",
                         safe.hard_errors)

if __name__=="__main__":unittest.main()
