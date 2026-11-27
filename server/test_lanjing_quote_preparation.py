"""Review-first quotations: no production DB, model, price site or send calls."""
import json
import unittest
from unittest.mock import patch

import test_email_inquiry_intake as FIXTURE
import email_ai_service as AIS


class ReviewFirstQuoteTests(unittest.TestCase):
    def setUp(self):
        FIXTURE.InquiryIntakeTests.setUp(self)
        ctx = patch.object(AIS.EOS, 'DEFAULT_QUOTE_CC', ())
        ctx.start(); self.addCleanup(ctx.stop)
    incoming = FIXTURE.InquiryIntakeTests.incoming
    classification = staticmethod(FIXTURE.InquiryIntakeTests.classification)
    process = FIXTURE.InquiryIntakeTests.process

    def seed(self):
        self.conn.execute("INSERT INTO products(code,name) VALUES('AO-168','AO-168')")
        iid = self.incoming(sender='buyer@gmail.com')
        self.process(iid)
        return iid

    @staticmethod
    def raw(**extra):
        return {**{'summary': '询价待核实', 'intent': '询价', 'requested_products': ['AO-168'],
            'requested_actions': ['quote'], 'questions': [], 'suggested_next_step': '核实身份',
            'suggested_reply_subject': 'Re: Additive inquiry',
            'suggested_reply_body': ('Thank you for your AO-168 inquiry. '
                'We can prepare a quotation after confirming your requirements.'),
            'confidence': .99, 'risk_flags': ['公司身份和国家未核实']}, **extra}

    def analyze(self, iid, **extra):
        with patch.object(AIS.AIP, 'analyze', return_value=self.raw(**extra)), \
             patch.object(AIS.QCS, 'lookup_latest', return_value={
                'ok': True, 'source_url': AIS.QCS.HISTORY_URL, 'missing_prices': [],
                'quotes': {'AO-168': {'price': 3.05, 'currency': 'USD', 'unit': 'kg', 'quote_mode': 'FOB', 'history_id': 64}}}):
            result = AIS.analyze_inbound(self.conn, iid)
        self.conn.commit()
        return result

    def test_unknown_country_and_empty_ai_body_never_invents_a_quotation(self):
        iid = self.seed()
        result = self.analyze(iid,suggested_reply_body='')
        self.assertEqual(result['status'], 'needs_review')
        self.assertFalse(result['reply_outbox_id'])
        self.assertFalse(result['created_draft'])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0], 0)
        self.assertFalse(self.conn.execute("SELECT 1 FROM ai_reply_clarifications").fetchone())
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM quotes').fetchone()[0], 0)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM whatsapp_outbox').fetchone()[0], 0)
        self.assertIsNone(self.conn.execute('SELECT first_touch_at FROM customers').fetchone()[0])

    def test_model_fabricated_price_and_claims_are_not_used(self):
        iid = self.seed()
        result=self.analyze(iid,suggested_reply_body='USD 999/kg, in stock, COA attached, delivery guaranteed.')
        # Never launder fabricated Provider promises into an editable offer.
        self.assertFalse(result['reply_outbox_id'])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],0)

    def test_lookup_failure_makes_blank_quote_not_refusal(self):
        iid = self.seed()
        with patch.object(AIS.AIP, 'analyze', return_value=self.raw()), \
             patch.object(AIS.QCS, 'lookup_latest', return_value={
                'ok': False, 'source_url': AIS.QCS.HISTORY_URL,
                'quotes': {}, 'missing_prices': ['AO-168'], 'error': 'site unavailable'}):
            result = AIS.analyze_inbound(self.conn, iid)
        self.assertTrue(result['reply_outbox_id'])
        row=dict(self.conn.execute("SELECT * FROM email_outbox").fetchone())
        self.assertIn("USD ____/kg",row['body_text'])
        self.assertTrue(AIS.CRC.approval_errors(self.conn,row))

    def test_current_needs_review_analysis_can_prepare_without_second_ai_call(self):
        iid = self.seed()
        with patch.object(AIS.AIP, 'analyze', return_value=self.raw()):
            original = AIS.analyze_inbound(self.conn, iid, create_draft=False)
        self.conn.commit()
        self.assertIsNone(original['reply_outbox_id'])
        with patch.object(AIS.AIP, 'analyze') as model, \
             patch.object(AIS.QCS, 'lookup_latest', return_value={'ok': False, 'quotes': {}, 'missing_prices': ['AO-168']}):
            first = AIS.create_draft_from_current_analysis(self.conn, iid)
            self.conn.commit()
            second = AIS.analyze_inbound(self.conn,iid,create_draft=True)
        model.assert_not_called()
        self.assertTrue(first['reply_outbox_id'])
        self.assertEqual(first['reply_outbox_id'],second['reply_outbox_id'])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],1)

    def test_wps_multiterm_reach_quote_creates_human_questions_not_outbound_draft(self):
        from test_wps_commercial_coverage import SOURCE
        iid=self.seed()
        self.conn.execute("INSERT INTO products(code,name) VALUES('AO-1010','AO-1010')")
        self.conn.execute("INSERT INTO products(code,name) VALUES('AO-1076','AO-1076')")
        self.conn.execute("UPDATE email_inbound SET body_text=? WHERE id=?",(SOURCE,iid))
        self.conn.commit()
        raw=self.raw(
            requested_products=['AO-168','AO-1010','AO-1076'],
            suggested_reply_body='We can supply all items with full REACH coverage.',
            risk_flags=[])
        quote_history={"ok":True,"source_url":"test://quote-history","error":None,
            "missing_prices":["AO-1010 CIF"],
            "quotes_by_term":{
                "FOB":{"AO-168":{"price":3.05,"supplier_name":"Factory A"},
                       "AO-1010":{"price":2.95,"supplier_name":"Factory A"},
                       "AO-1076":{"price":2.90,"supplier_name":"Factory A"}},
                "CIF":{"AO-168":{"price":3.50,"supplier_name":"Factory B","destination":"Genova"},
                       "AO-1010":{"price":3.30,"supplier_name":"Factory B","destination":"Genova"},
                       "AO-1076":{"price":3.15,"supplier_name":"Factory B","destination":"Genova"}},
            }}
        with patch.object(AIS.AIP,"analyze",return_value=raw), \
             patch.object(AIS.QCS,"lookup_modes",return_value=quote_history):
            result=AIS.analyze_inbound(self.conn,iid,create_draft=True)
        self.conn.commit()
        self.assertEqual(result['status'],'needs_human')
        self.assertFalse(result.get('reply_outbox_id'))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],0)
        entry=self.conn.execute('SELECT questions_json,state FROM ai_reply_clarifications').fetchone()
        self.assertEqual(entry['state'],'pending')
        prompts=json.loads(entry['questions_json'])
        self.assertEqual(len(prompts),1)
        self.assertIn('REACH',prompts[0]['question'])
        self.assertIn('OR',prompts[0]['question'])
        self.assertNotIn('FOB/CIF',prompts[0]['question'])

    def test_confirmed_do_not_send_is_not_automatically_overridden(self):
        iid = self.seed()
        self.conn.execute('UPDATE contacts SET is_do_not_send=1'); self.conn.commit()
        result = self.analyze(iid)
        self.assertIsNone(result['reply_outbox_id'])

    def test_excluded_customer_not_automatically_reopened(self):
        iid = self.seed()
        self.conn.execute('UPDATE customers SET excluded=1'); self.conn.commit()
        self.assertIsNone(self.analyze(iid)['reply_outbox_id'])

    def test_unrequested_catalog_product_not_added_to_quote(self):
        iid = self.seed()
        self.conn.execute("INSERT INTO products(code,name) VALUES('AO-1010','AO-1010')"); self.conn.commit()
        result = self.analyze(iid, requested_products=['AO-1010'])
        self.assertIsNone(result['reply_outbox_id'])

    def test_nonquote_risky_reply_still_requires_review(self):
        iid = self.seed()
        result = self.analyze(iid, requested_actions=['other'])
        # Identity uncertainty from Provider is an internal REVIEW NOTE; a
        # customer cannot receive mail without the usual actual approval.
        self.assertTrue(result['reply_outbox_id'])
        self.assertEqual(self.conn.execute(
            "SELECT status FROM email_outbox WHERE id=?",
            (result['reply_outbox_id'],)).fetchone()[0],'awaiting_approval')

    def test_similar_grade_suffix_not_exact_requested_product(self):
        iid = self.seed()
        self.conn.execute("UPDATE email_inbound SET body_text='Please quote AO-1680' WHERE id=?", (iid,)); self.conn.commit()
        self.assertFalse(AIS.quote_preparation_available(self.conn, iid, self.raw()))

    def test_catalog_alias_is_valid_grounded_product(self):
        iid = self.seed()
        self.conn.execute("UPDATE products SET aliases='[\"Irgafos 168\"]' WHERE code='AO-168'")
        self.conn.execute("UPDATE email_inbound SET body_text='Please quote Irgafos 168' WHERE id=?", (iid,)); self.conn.commit()
        self.assertTrue(AIS.quote_preparation_available(self.conn, iid, self.raw()))

    def test_duplicate_analyze_does_not_regenerate_or_overwrite_edited_draft(self):
        iid = self.seed()
        first = self.analyze(iid)
        self.conn.execute("UPDATE email_outbox SET body_text='Human-edited quotation' WHERE id=?",(first['reply_outbox_id'],))
        self.conn.commit()
        with patch.object(AIS.AIP, 'analyze') as model:
            second = AIS.analyze_inbound(self.conn, iid)
        model.assert_not_called()
        self.assertEqual(first['reply_outbox_id'], second['reply_outbox_id'])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],1)
        self.assertEqual(self.conn.execute('SELECT body_text FROM email_outbox').fetchone()[0],'Human-edited quotation')


if __name__ == '__main__': unittest.main()
