"""Warm human-readable followup style; tests use fictional records only."""
import datetime
import os
import tempfile
import unittest
from unittest.mock import patch

import db
import email_ai_provider as AIP
import email_followup_service as EFS
import opportunity_service as OPS


class WarmCommercialFollowupTests(unittest.TestCase):
    def setUp(self):
        fd, self.path=tempfile.mkstemp(prefix="warm-quote-synthetic-",suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.addCleanup(lambda:os.path.exists(self.path) and os.unlink(self.path))
        self.conn=db.get_conn(self.path)
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        now=db.now_str()
        self.conn.execute("""INSERT INTO customers(
            id,name,status,country,created_at,updated_at)
            VALUES('CUS-WARM','Fictional Polymer Buyer','已发邮件',
                   'India',?,?)""",(now,now))
        self.conn.execute("""INSERT INTO contacts(
            id,customer_id,name,role,role_class,email,is_primary,is_do_not_send,
            verify_result)
            VALUES('CON-WARM','CUS-WARM','Anita Shah','Purchasing Manager','采购',
                   'anita@example.invalid',1,0,'通过')""")
        codes=["UV-234","UV-P","HALS-944","HALS-770"]
        for code in codes:
            self.conn.execute(
                "INSERT INTO products(code,name,category,source) VALUES(?,?,?,?)",
                (code,code,"stabilizers","synthetic"))
        opp=OPS.create_opportunity(
            self.conn,"CUS-WARM",title="Synthetic additives quotation",
            stage="quote_sample",product_codes=codes,actor="test")
        self.oid=opp["id"]
        self.sent_at="2026-10-23 14:13:00"
        self.conn.execute("""INSERT INTO events(
            id,customer_id,channel,direction,event_type,subject,body,
            occurred_at_bj,created_at)
            VALUES('EVT-WARM','CUS-WARM','email','out','跟进','Original quotation',
                   'Here are four grades from Qingdao Lanjing Chemical in China.',
                   ?,?)""",(self.sent_at,now))
        self.conn.execute("""INSERT INTO email_outbox(
            id,customer_id,contact_id,crm_event_id,to_addr,status,smtp_message_id,
            sent_at,created_at,updated_at)
            VALUES('EML-WARM-SENT','CUS-WARM','CON-WARM','EVT-WARM',
                   'anita@example.invalid','sent','<warm-sent@example.invalid>',
                   ?,?,?)""",(self.sent_at,now,now))
        self.conn.execute("""UPDATE email_outbox SET subject='Original quotation',
            body_text='Here are four grades from Qingdao Lanjing Chemical in China.'
            WHERE id='EML-WARM-SENT'""")
        for idx,code in enumerate(codes):
            self.conn.execute("""INSERT INTO quotes(
                id,customer_id,event_id,opportunity_id,product_code,
                price,currency,created_at)
                VALUES(?,'CUS-WARM','EVT-WARM',?,?,?,'USD',?)""",
                (f"QUO-WARM-{idx}",self.oid,code,15+idx,now))
        due=(datetime.datetime.now()-datetime.timedelta(hours=1)).strftime(
            "%Y-%m-%d %H:%M:%S")
        self.conn.execute("""INSERT INTO tasks(
            id,customer_id,opportunity_id,task_type,kind,status,
            action,due_date,is_send,created_at,updated_at)
            VALUES('TSK-WARM','CUS-WARM',?,
                   'opportunity_follow_quote_sample','follow_up','open',
                   'Follow up on confirmed quotation',?,1,?,?)""",
            (self.oid,due,now,now))
        self.conn.commit()

    def test_rejected_followup_is_rewritten_and_preserves_original_thread(self):
        self.conn.execute("UPDATE tasks SET task_type='no_reply_followup',opportunity_id=NULL,action='第7天跟进，不重复完整产品列表' WHERE id='TSK-WARM'")
        self.conn.execute("DELETE FROM quotes WHERE customer_id='CUS-WARM'")
        self.conn.execute("DELETE FROM sales_opportunities WHERE customer_id='CUS-WARM'")
        self.conn.execute("UPDATE events SET subject='Additive supply',body='We can supply UV stabilizers for polymer compounds.' WHERE id='EVT-WARM'")
        self.conn.execute("UPDATE email_outbox SET subject='Additive supply',body_text='We can supply UV stabilizers for polymer compounds.' WHERE id='EML-WARM-SENT'")
        self.conn.commit()
        task=dict(self.conn.execute("SELECT * FROM tasks WHERE id='TSK-WARM'").fetchone())
        contact=dict(self.conn.execute("SELECT * FROM contacts WHERE id='CON-WARM'").fetchone())
        gen=EFS._upsert_state(self.conn,task=task,existing=None,contact_id=contact["id"],
            input_hash="old-rejected-copy",anchor_at=self.sent_at,status="needs_review",
            block_reason=None,risks=["repeated_product_list_in_followup"],
            subject="Old rejected copy",body="UV-234, UV-P, HALS-944 and HALS-770.",
            provider_payload={"followup_decision":"draft"},outbox_id=None)
        self.conn.commit()
        raw={"suggested_subject":"Unrelated model subject",
             "suggested_body":"Dear Anita,\n\nJust following up on my note about UV stabilizer supply. Does your team have any current requirements we could discuss?",
             "confidence":0.92,"risk_flags":[],"focus_products":[],"followup_decision":"draft"}
        with patch.object(EFS,"_block_reason",return_value=(None,self.sent_at,contact)),patch.object(AIP,"generate_followup",return_value=raw) as provider:
            result=EFS.generate_for_task(self.conn,"TSK-WARM",create_draft=True)
        provider.assert_called_once()
        ctx=provider.call_args.args[0]
        self.assertEqual(ctx["followup_copy_repair"]["attempt"],1)
        self.assertEqual(ctx["followup_copy_repair"]["prior_risk_flags"],["repeated_product_list_in_followup"])
        self.assertEqual(result["id"],gen)
        self.assertEqual(result["status"],"generated",result.get("risk_flags"))
        self.assertTrue(result["created_draft"])
        out=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id=?",(result["outbox_id"],)).fetchone())
        self.assertEqual(out["subject"],"Re: Additive supply")
        self.assertEqual(out["in_reply_to"],"<warm-sent@example.invalid>")
        self.assertEqual(out["status"],"awaiting_approval")
        self.assertEqual(out["approval_status"],"awaiting_approval")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox WHERE status='sent'").fetchone()[0],1)

    def test_sent_quotation_reference_contains_all_four_grades_and_real_date(self):
        ref=EFS._confirmed_quotation_reference(self.conn,"CUS-WARM",self.oid)
        self.assertEqual(ref["sent_at_beijing"],self.sent_at)
        self.assertEqual(ref["sent_outbox_id"],"EML-WARM-SENT")
        self.assertEqual(ref["product_codes"],
                         ["UV-234","UV-P","HALS-944","HALS-770"])
        self.assertNotIn("price",ref)
        self.assertNotIn("valid_until",ref)

    def test_unsent_or_ambiguous_quote_never_becomes_sent_context(self):
        self.conn.execute("UPDATE email_outbox SET status='delivery_unconfirmed' WHERE id='EML-WARM-SENT'")
        self.assertIsNone(EFS._confirmed_quotation_reference(
            self.conn,"CUS-WARM",self.oid))
        self.conn.execute("UPDATE email_outbox SET status='sent',sent_at=NULL WHERE id='EML-WARM-SENT'")
        self.assertIsNone(EFS._confirmed_quotation_reference(
            self.conn,"CUS-WARM",self.oid))

    def test_mocked_provider_gets_proven_quote_codes_date_and_tone_rules(self):
        contact=dict(self.conn.execute(
            "SELECT * FROM contacts WHERE id='CON-WARM'").fetchone())
        payload={
            "suggested_subject":"Re: Original quotation",
            "suggested_body":(
                "Dear Anita,\n\nI hope you are having a good week.\n\n"
                "I am following up on my quotation sent on October 23 for "
                "UV-234, UV-P, HALS-944 and HALS-770. "
                "Have you had a chance to review the offer? "
                "I would appreciate hearing your thoughts or any upcoming "
                "purchasing plans for these additives."),
            "confidence":0.92,"risk_flags":[],
            "focus_products":["UV-234","UV-P","HALS-944","HALS-770"],
        }
        with patch.object(EFS,"_block_reason",
             return_value=(None,self.sent_at,contact)),\
             patch.object(AIP,"generate_followup",return_value=payload) as provider:
            result=EFS.generate_for_task(
                self.conn,"TSK-WARM",create_draft=False)
        self.assertEqual(result["status"],"generated")
        ctx=provider.call_args.args[0]
        self.assertEqual(ctx["confirmed_quotation_reference"]["product_codes"],
                         ["UV-234","UV-P","HALS-944","HALS-770"])
        self.assertEqual(ctx["confirmed_quotation_reference"]["sent_at_beijing"],
                         self.sent_at)
        self.assertEqual(ctx["contact"]["role_class"],"采购")
        self.assertTrue(any("warm" in x for x in ctx["constraints"]["rules"]))
        self.assertTrue(any("actual objective" in x for x in ctx["constraints"]["rules"]))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox WHERE status='awaiting_approval'"
        ).fetchone()[0],0)

    def test_polite_no_china_repetition_is_safe_in_existing_quote_thread(self):
        text=("Dear Anita,\n\nI hope you are having a nice week. "
              "I wanted to follow up on my quotation sent October 23 for "
              "UV-234, UV-P, HALS-944 and HALS-770. "
              "Have you had a chance to review the prices? "
              "I would welcome your thoughts and any upcoming purchasing plans.")
        with patch.object(EFS.LBC,"validate_customer_facing_text",return_value=[]):
            normalized=EFS._normalize(
                {"suggested_body":text,"suggested_subject":"Re: Quotation",
                 "focus_products":["UV-234","UV-P","HALS-944","HALS-770"],
                 "risk_flags":[]},
                {"latest_outbound":{"subject":"Quotation","body":"Old confirmed offer in China"},
                 "allowed_products":[{"code":x,"aliases":[]} for x in
                   ("UV-234","UV-P","HALS-944","HALS-770")],
                 "task":{"task_type":"opportunity_follow_quote_sample"},
                 "confirmed_quotation_reference":{"product_codes":[
                    "UV-234","UV-P","HALS-944","HALS-770"]}})
        self.assertNotIn("missing_china_origin",normalized["risk_flags"])
        self.assertNotIn("repeated_product_list_in_followup",normalized["risk_flags"])
        self.assertEqual(normalized["risk_flags"],[])


if __name__=="__main__":
    unittest.main()
