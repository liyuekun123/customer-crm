import os
import tempfile
import unittest
from unittest import mock

import db
from db import IdGen
from importers import common as C
import opportunity_commercial_service as OCS
import email_ai_service as EAIS
import email_result_service as ERS
import opportunity_service as OPS
import opportunity_task_service as OTS
import task_work_service as TWS


class OpportunityCommercialServiceTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix='opp-commercial-', suffix='.db')
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,country,profile_md,created_at,updated_at)
               VALUES('CUS-OC','Commercial Co','跟进中','India','verified converter',?,?)""",
            (now, now),
        )
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,email,is_primary,is_do_not_send) VALUES('CON-OC','CUS-OC','Buyer','buyer@example.com',1,0)"
        )
        self.conn.execute(
            "INSERT INTO products(code,name,category,source) VALUES('AO-1010','Antioxidant 1010','ANTIOXIDANTS','test')"
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _opp(self, products=None):
        return OPS.create_opportunity(
            self.conn, 'CUS-OC', title='AO project', stage='qualified',
            product_codes=products or [], application='PP compound', actor='test',
        )

    def _seed_email_reply(self, opp_id, body, *, actions, products=None, suffix='1'):
        reply_at = f'2026-10-03 1{suffix}:00:00'
        event_id = C.add_event(
            self.conn, IdGen(self.conn, 'events', 'EVT'), 'CUS-OC',
            channel='email', direction='in', event_type='客户回复',
            occurred_at_bj=reply_at, subject='Re: project',
            body=body, source='test', contact_id='CON-OC',
        )
        now = db.now_str()
        task_id = C.add_structured_task(
            self.conn, IdGen(self.conn, 'tasks', 'TSK'), 'CUS-OC',
            opportunity_id=opp_id, action='处理客户回复', due_date=reply_at,
            event_id=event_id, kind='action', priority='A', note='reply review',
            is_send=0, task_type='reply_review', trigger_type='customer_reply',
            trigger_at=reply_at, requires_approval=True,
            policy={'channel':'email','requires_approval':True},
            source_event_id=event_id,
        )
        inbound_id = f'INB-OC-{suffix}'
        self.conn.execute(
            """INSERT INTO email_inbound(
                 id,imap_folder,imap_uidvalidity,imap_uid,message_id_norm,references_json,
                 from_addr,to_json,cc_json,subject,body_text,attachments_json,received_at_bj,
                 kind,match_status,customer_id,contact_id,event_id,task_id,created_at,updated_at
               ) VALUES(?,?,?,?,?,'[]','buyer@example.com','[]','[]','Re: project',?,'[]',?,
                        'reply','applied','CUS-OC','CON-OC',?,?,?,?)""",
            (
                inbound_id,'INBOX','1',f'8{suffix}',f'<oc-{suffix}@example.test>',body,
                reply_at,event_id,task_id,now,now,
            ),
        )
        analysis_id = f'AIR-OC-{suffix}'
        import json
        self.conn.execute(
            """INSERT INTO email_reply_analysis(
                 id,inbound_id,customer_id,event_id,provider,prompt_version,input_hash,status,
                 summary,suggested_intent,requested_products_json,unsupported_products_json,
                 requested_actions_json,questions_json,risk_flags_json,confidence,
                 created_at,updated_at,analyzed_at
               ) VALUES(?,?,?,?, 'test','v1',?,'analyzed','commercial request','询价',?, '[]',?, '[]','[]',0.95,?,?,?)""",
            (
                analysis_id,inbound_id,'CUS-OC',event_id,f'hash-{suffix}',
                json.dumps(products or [], ensure_ascii=False),
                json.dumps(actions, ensure_ascii=False),now,now,now,
            ),
        )
        # Simulate a genuinely provider-authored response. Production no
        # longer substitutes canned English when a saved analysis lacks copy.
        if not products and 'quote' in actions:
            ai_reply = "Could you share the exact antioxidant grades you need quoted?"
        elif 'sample' in actions:
            ai_reply = (
                "Thanks for considering AO-1010. We can review the sample "
                "request. What quantity and delivery details would suit you?"
            )
            if 'tds' in actions:
                ai_reply += "\n\nPlease find attached the AO-1010 TDS."
        else:
            ai_reply = (
                "Thanks for your inquiry. We can prepare the AO-1010 "
                "commercial offer for your review once prices are confirmed."
            )
        self.conn.execute(
            "UPDATE email_reply_analysis SET reply_subject=?,reply_body=? WHERE id=?",
            ('Re: project', ai_reply, analysis_id),
        )
        self.conn.commit()
        return {'event_id': event_id, 'task_id': task_id, 'inbound_id': inbound_id}

    def test_quote_request_uses_shared_history_and_missing_price_never_blocks_draft_readiness(self):
        opp = self._opp(['AO-1010'])
        self._seed_email_reply(
            opp['id'], 'Please quote AO-1010 CIF Busan for 5 MT.',
            actions=['quote'], products=['AO-1010'], suffix='1',
        )
        before = (
            self.conn.execute('SELECT COUNT(*) FROM tasks').fetchone()[0],
            self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],
            self.conn.execute('SELECT COUNT(*) FROM whatsapp_outbox').fetchone()[0],
        )
        lookup = {
            'ok': True, 'source_url':'https://quote.example/history',
            'quotes':{'AO-1010':{'product':'AO-1010','price':None,'currency':'USD','unit':'kg','quote_mode':'CIF','destination':None,'history_id':None,'source':'quote_calculator'}},
            'missing_prices':['AO-1010'], 'mode_hint':'CIF', 'error':None,
        }
        with mock.patch.object(OCS.QCS, 'lookup_latest', return_value=lookup) as called:
            out = OCS.assess(self.conn, opp['id'], fetch_quote_history=True)
        self.assertEqual(out['status'], 'ready')
        self.assertEqual(out['requested_work'], ['quote'])
        self.assertEqual(out['products'], ['AO-1010'])
        self.assertEqual(out['quote_history']['missing_prices'], ['AO-1010'])
        self.assertEqual(out['quote_history']['missing_price_policy'], 'editable_blank_not_holding_reply')
        self.assertNotIn('quantity', out['non_blocking_questions'])
        self.assertIn('destination_port', out['non_blocking_questions'])
        called.assert_called_once()
        after = (
            self.conn.execute('SELECT COUNT(*) FROM tasks').fetchone()[0],
            self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],
            self.conn.execute('SELECT COUNT(*) FROM whatsapp_outbox').fetchone()[0],
        )
        self.assertEqual(after, before)

    def test_sample_and_tds_are_detected_from_customer_text_without_promising_anything(self):
        opp = self._opp(['AO-1010'])
        self._seed_email_reply(
            opp['id'], 'Please send AO-1010 sample and TDS for our evaluation.',
            actions=['sample','tds'], products=['AO-1010'], suffix='2',
        )
        with mock.patch.object(OCS.QCS, 'lookup_latest', side_effect=AssertionError('quote history not needed')):
            out = OCS.assess(self.conn, opp['id'], fetch_quote_history=True)
        self.assertEqual(out['status'], 'ready')
        self.assertEqual(out['requested_work'], ['sample','technical_docs'])
        self.assertEqual(out['requested_documents'], ['TDS'])
        self.assertIn('sample_quantity', out['non_blocking_questions'])
        self.assertIn('sample_shipping_details', out['non_blocking_questions'])
        self.assertFalse(out['quote_history']['required'])
        self.assertFalse(out['creates_outbox'])
        self.assertFalse(out['sends'])

    def test_no_linked_customer_request_fails_closed_without_quote_lookup(self):
        opp = self._opp(['AO-1010'])
        with mock.patch.object(OCS.QCS, 'lookup_latest', side_effect=AssertionError('must not lookup')):
            out = OCS.assess(self.conn, opp['id'], fetch_quote_history=True)
        self.assertEqual(out['status'], 'needs_clarification')
        self.assertEqual(out['reason'], 'no_reliable_linked_customer_reply')
        self.assertEqual(out['requested_work'], [])
        self.assertIsNone(out['evidence'])
        self.assertTrue(out['read_only'])

    def test_literal_product_from_analysis_can_fill_empty_opportunity_product_scope(self):
        opp = self._opp([])
        self._seed_email_reply(
            opp['id'], 'Could you quote AO-1010 FOB?',
            actions=['quote'], products=['AO-1010'], suffix='3',
        )
        out = OCS.assess(self.conn, opp['id'])
        self.assertEqual(out['products'], ['AO-1010'])
        self.assertEqual(out['missing_required'], [])
        self.assertEqual(out['status'], 'ready')

    def test_general_worker_shadow_exposes_commercial_assessment_without_quote_network_or_outbox(self):
        opp = self._opp(['AO-1010'])
        seeded = self._seed_email_reply(
            opp['id'], 'Please quote AO-1010 FOB for 10 MT.',
            actions=['quote'], products=['AO-1010'], suffix='4',
        )
        # The customer reply has already been analyzed/handled; the Opportunity
        # can now own one commercial execution Task while preserving the reply
        # event as its factual source.
        now = db.now_str()
        self.conn.execute(
            """UPDATE tasks SET status='done',processing_state='done',done_at=?,updated_at=?
               WHERE id=?""",
            (now, now, seeded['task_id']),
        )
        self.conn.commit()
        materialized = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        self.assertEqual(materialized['task_type'], 'opportunity_prepare_quote_sample')
        self.conn.commit()
        task_id = materialized['task_id']
        before = (
            self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],
            self.conn.execute('SELECT COUNT(*) FROM whatsapp_outbox').fetchone()[0],
        )
        with mock.patch.object(
            OCS.QCS, 'lookup_latest', side_effect=AssertionError('Shadow must not call quote history')
        ):
            context = TWS.load_task_context(self.conn, task_id)
            cls = TWS.classify_task(context['task'])
            facts = TWS.evaluate_task_facts(context, cls)
            plan = TWS.plan_task_action(context, cls, facts)
            self.assertEqual(context['commercial_assessment']['status'], 'ready')
            self.assertEqual(context['commercial_assessment']['requested_work'], ['quote'])
            self.assertEqual(context['commercial_assessment']['products'], ['AO-1010'])
            self.assertFalse(context['commercial_assessment']['quote_history']['looked_up'])
            self.assertEqual(plan['action'], 'would_prepare_commercial_execution')
            self.assertIn('客户明确请求=quote', plan['reason'])

            queue = TWS.queue_snapshot(conn=self.conn, limit=100)
            item = next(x for x in queue['items'] if x['id'] == task_id)
            old_get_conn = TWS.get_conn
            TWS.get_conn = lambda: db.get_conn(self.path)
            try:
                shadow = TWS._shadow_items([item])[0]
            finally:
                TWS.get_conn = old_get_conn
            self.assertEqual(shadow['commercial_assessment']['status'], 'ready')
            self.assertEqual(
                shadow['planned_action']['action'], 'would_prepare_commercial_execution'
            )
        after = (
            self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],
            self.conn.execute('SELECT COUNT(*) FROM whatsapp_outbox').fetchone()[0],
        )
        self.assertEqual(after, before)

    def test_general_worker_routes_missing_commercial_request_to_clarification_without_draft(self):
        opp = self._opp(['AO-1010'])
        materialized = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        task_id = materialized['task_id']
        with mock.patch.object(
            OCS.QCS, 'lookup_latest', side_effect=AssertionError('fact gate must remain local')
        ):
            context = TWS.load_task_context(self.conn, task_id)
            cls = TWS.classify_task(context['task'])
            facts = TWS.evaluate_task_facts(context, cls)
            plan = TWS.plan_task_action(context, cls, facts)
        self.assertEqual(context['commercial_assessment']['status'], 'needs_clarification')
        self.assertEqual(plan['action'], 'would_prepare_commercial_clarification')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0], 0)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM whatsapp_outbox').fetchone()[0], 0)

    def _materialize_commercial_after_reply(self, opp_id, seeded):
        now = db.now_str()
        self.conn.execute(
            """UPDATE tasks SET status='done',processing_state='done',done_at=?,updated_at=?
               WHERE id=?""",
            (now, now, seeded['task_id']),
        )
        self.conn.commit()
        materialized = OTS.materialize_opportunity(self.conn, opp_id, actor='test')
        self.conn.commit()
        self.assertEqual(materialized['task_type'], 'opportunity_prepare_quote_sample')
        return materialized['task_id']

    def test_commercial_draft_mode_creates_threaded_quote_with_blank_missing_price_and_no_provider_call(self):
        opp = self._opp(['AO-1010'])
        seeded = self._seed_email_reply(
            opp['id'], 'Please quote AO-1010 CIF Busan for 5 MT.',
            actions=['quote'], products=['AO-1010'], suffix='5',
        )
        task_id = self._materialize_commercial_after_reply(opp['id'], seeded)
        lookup = {
            'ok': True, 'source_url':'https://quote.example/history',
            'quotes':{
                'AO-1010':{
                    'product':'AO-1010','price':None,'currency':'USD','unit':'kg',
                    'quote_mode':'CIF','destination':'Busan','history_id':None,
                    'source':'quote_calculator',
                }
            },
            'missing_prices':['AO-1010'], 'mode_hint':'CIF', 'error':None,
        }
        old_get_conn = TWS.get_conn
        TWS.get_conn = lambda: db.get_conn(self.path)
        try:
            with mock.patch.object(OCS.QCS, 'lookup_latest', return_value=lookup) as quote_lookup, \
                 mock.patch.object(EAIS.AIP, 'analyze', side_effect=AssertionError('commercial draft must reuse saved analysis')):
                result = TWS.process_batch(1, mode='draft')
        finally:
            TWS.get_conn = old_get_conn
        self.assertEqual(result['summary']['drafts_prepared'], 1)
        item = result['items'][0]
        self.assertEqual(item['id'], task_id)
        self.assertEqual(item['draft_mode']['action'], 'created_awaiting_approval_draft')
        self.assertEqual(item['draft_mode']['missing_prices'], ['AO-1010'])
        self.assertEqual(item['draft_mode']['missing_price_policy'], 'editable_blank_not_holding_reply')
        quote_lookup.assert_called_once()
        row = self.conn.execute(
            """SELECT * FROM email_outbox WHERE task_id=? ORDER BY created_at DESC,id DESC LIMIT 1""",
            (task_id,),
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row['status'], 'awaiting_approval')
        self.assertEqual(row['approval_status'], 'awaiting_approval')
        self.assertEqual(row['reply_to_inbound_id'], seeded['inbound_id'])
        self.assertIn('AO-1010 unspecified | CIF Busan: USD ____/kg', row['body_text'])
        self.assertIn('Thanks for your inquiry.', row['body_text'])
        self.assertIsNone(row['approved_at'])
        self.assertIsNone(row['scheduled_at'])
        self.assertIsNone(row['sent_at'])
        task = self.conn.execute(
            "SELECT processing_state,note FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
        self.assertEqual(task['processing_state'], 'awaiting_approval')
        self.assertIn('commercial_work=quote', task['note'])

        old_get_conn = TWS.get_conn
        TWS.get_conn = lambda: db.get_conn(self.path)
        try:
            second = TWS.process_batch(1, mode='draft')
        finally:
            TWS.get_conn = old_get_conn
        self.assertEqual(second['selected'], 0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox WHERE task_id=?", (task_id,)
        ).fetchone()[0], 1)

    def test_commercial_draft_checks_approval_cap_before_quote_history_lookup(self):
        opp = self._opp(['AO-1010'])
        seeded = self._seed_email_reply(
            opp['id'], 'Please quote AO-1010 FOB for 10 MT.',
            actions=['quote'], products=['AO-1010'], suffix='6',
        )
        task_id = self._materialize_commercial_after_reply(opp['id'], seeded)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-OC-CAP','Approval Budget Holder','跟进中',?,?)""",
            (now, now),
        )
        for i in range(10):
            self.conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,to_addr,subject,body_text,status,approval_status,
                     content_hash,created_at,updated_at
                   ) VALUES(?,?,?,?,?,'awaiting_approval','awaiting_approval',?,?,?)""",
                (
                    f'EML-OC-CAP-{i}','CUS-OC-CAP',f'cap{i}@example.com','cap','cap',
                    f'oc-cap-{i}',now,now,
                ),
            )
        self.conn.commit()
        old_get_conn = TWS.get_conn
        TWS.get_conn = lambda: db.get_conn(self.path)
        try:
            with mock.patch.object(
                OCS.QCS, 'lookup_latest',
                side_effect=AssertionError('quote history must not run while approval cap is full'),
            ):
                result = TWS.process_batch(1, mode='draft')
        finally:
            TWS.get_conn = old_get_conn
        item = result['items'][0]
        self.assertEqual(item['id'], task_id)
        self.assertEqual(item['draft_mode']['action'], 'draft_blocked')
        self.assertEqual(item['draft_mode']['generation_status'], 'approval_cap_reached')
        task = self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
        self.assertEqual(task['processing_state'], 'awaiting_capacity')
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox WHERE task_id=?", (task_id,)
        ).fetchone()[0], 0)

    def test_real_commercial_quote_send_advances_to_quote_sample_and_waits_without_duplicate_followup(self):
        opp = self._opp(['AO-1010'])
        seeded = self._seed_email_reply(
            opp['id'], 'Please quote AO-1010 FOB for 10 MT.',
            actions=['quote'], products=['AO-1010'], suffix='7',
        )
        task_id = self._materialize_commercial_after_reply(opp['id'], seeded)
        lookup = {
            'ok': True, 'source_url':'https://quote.example/history',
            'quotes':{
                'AO-1010':{
                    'product':'AO-1010','price':2.95,'currency':'USD','unit':'kg',
                    'quote_mode':'FOB','destination':None,'history_id':'QH-1',
                    'source':'quote_calculator',
                }
            },
            'missing_prices':[], 'mode_hint':'FOB', 'error':None,
        }
        old_get_conn = TWS.get_conn
        TWS.get_conn = lambda: db.get_conn(self.path)
        try:
            with mock.patch.object(OCS.QCS, 'lookup_latest', return_value=lookup):
                drafted = TWS.process_batch(1, mode='draft')
        finally:
            TWS.get_conn = old_get_conn
        self.assertEqual(drafted['summary']['drafts_prepared'], 1)
        email_id = drafted['items'][0]['draft_mode']['outbox_id']
        row = self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?", (email_id,)
        ).fetchone()
        self.assertEqual(row['task_id'], task_id)
        self.assertIn('AO-1010 unspecified | FOB Qingdao: USD ____/kg', row['body_text'])
        content_hash = row['content_hash']
        now = db.now_str()
        self.conn.execute(
            """UPDATE email_outbox SET status='scheduled',approval_status='approved',
               approved_content_hash=?,approved_at=?,approved_by='test',
               email_mcp_msgid=?,scheduled_at=?,updated_at=? WHERE id=?""",
            (content_hash, now, f'job-{email_id}', now, now, email_id),
        )
        self.conn.commit()
        sent = ERS.apply_email_result(
            self.conn, email_id,
            {
                'external_id':email_id, 'msgid':f'job-{email_id}',
                'request_hash':content_hash, 'status':'sent',
                'smtp_status':'sent', 'archive_status':'archived',
                'smtp_message_id':f'<{email_id}@example.test>',
                'sent_at':'2026-10-04 15:00:00',
            },
        )
        self.conn.commit()
        self.assertTrue(sent['opportunity_signal']['applied'])
        self.assertEqual(sent['opportunity_signal']['source_task_type'], 'opportunity_prepare_quote_sample')
        self.assertEqual(sent['opportunity_signal']['stage_before'], 'qualified')
        self.assertEqual(sent['opportunity_signal']['stage_after'], 'quote_sample')
        self.assertEqual(OPS.get_opportunity(self.conn, opp['id'])['stage'], 'quote_sample')
        commercial = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
        self.assertEqual(commercial['status'], 'done')
        self.assertEqual(commercial['processing_state'], 'done')
        waits = self.conn.execute(
            """SELECT * FROM tasks WHERE opportunity_id=? AND status='open'
               AND task_type='opportunity_wait_reply'""", (opp['id'],)
        ).fetchall()
        self.assertEqual(len(waits), 1)
        reconciled = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        self.assertEqual(reconciled['status'], 'existing_task')
        self.assertEqual(reconciled['task_id'], waits[0]['id'])
        self.assertEqual(self.conn.execute(
            """SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND status='open'
               AND task_type='opportunity_follow_quote_sample'""", (opp['id'],)
        ).fetchone()[0], 0)

    def test_sample_and_tds_draft_is_deterministic_and_missing_attachment_stays_incomplete(self):
        opp = self._opp(['AO-1010'])
        seeded = self._seed_email_reply(
            opp['id'], 'Please send AO-1010 sample and TDS for evaluation.',
            actions=['sample','tds'], products=['AO-1010'], suffix='8',
        )
        task_id = self._materialize_commercial_after_reply(opp['id'], seeded)
        old_get_conn = TWS.get_conn
        TWS.get_conn = lambda: db.get_conn(self.path)
        try:
            with mock.patch.object(
                EAIS.AIP, 'analyze',
                side_effect=AssertionError('sample/document commercial draft must not call AI again'),
            ), mock.patch.object(
                EAIS.EAS, 'auto_select',
                return_value={
                    'requested':True, 'doc_types':['TDS'], 'products':['AO-1010'],
                    'attachments':[], 'unresolved':['未找到 AO-1010 TDS'],
                },
            ):
                result = TWS.process_batch(1, mode='draft')
        finally:
            TWS.get_conn = old_get_conn
        self.assertEqual(result['summary']['drafts_prepared'], 1)
        item = result['items'][0]
        self.assertEqual(item['id'], task_id)
        self.assertEqual(item['draft_mode']['action'], 'created_attachment_pending_draft')
        self.assertTrue(item['draft_mode']['attachment_pending'])
        row = self.conn.execute(
            "SELECT * FROM email_outbox WHERE task_id=?", (task_id,)
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row['status'], 'draft')
        self.assertEqual(row['approval_status'], 'awaiting_approval')
        self.assertEqual(row['reply_to_inbound_id'], seeded['inbound_id'])
        self.assertIn('Please find attached the AO-1010 TDS.', row['body_text'])
        self.assertIn('We can review the sample request.', row['body_text'])
        self.assertIn('What quantity and delivery details', row['body_text'])
        self.assertNotIn('sample has been shipped', row['body_text'].lower())
        self.assertNotIn('sample is available', row['body_text'].lower())
        self.assertEqual(row['attachments_json'], '[]')
        self.assertIsNone(row['approved_at'])
        self.assertIsNone(row['scheduled_at'])
        self.assertIsNone(row['sent_at'])

    def test_missing_product_creates_minimal_clarification_and_real_send_does_not_advance_quote_stage(self):
        opp = self._opp([])
        seeded = self._seed_email_reply(
            opp['id'], 'Please quote for our antioxidant requirement.',
            actions=['quote'], products=[], suffix='9',
        )
        task_id = self._materialize_commercial_after_reply(opp['id'], seeded)
        old_get_conn = TWS.get_conn
        TWS.get_conn = lambda: db.get_conn(self.path)
        try:
            with mock.patch.object(
                OCS.QCS, 'lookup_latest', side_effect=AssertionError('clarification must not query price history')
            ), mock.patch.object(
                EAIS.AIP, 'analyze', side_effect=AssertionError('clarification must reuse saved analysis')
            ):
                drafted = TWS.process_batch(1, mode='draft')
        finally:
            TWS.get_conn = old_get_conn
        self.assertEqual(drafted['summary']['drafts_prepared'], 1)
        item = drafted['items'][0]
        self.assertEqual(item['planned_action']['action'], 'would_prepare_commercial_clarification')
        email_id = item['draft_mode']['outbox_id']
        row = self.conn.execute('SELECT * FROM email_outbox WHERE id=?', (email_id,)).fetchone()
        self.assertEqual(row['status'], 'awaiting_approval')
        self.assertIn('Could you share the exact antioxidant grades', row['body_text'])
        self.assertNotIn('USD', row['body_text'])
        task = self.conn.execute('SELECT note FROM tasks WHERE id=?', (task_id,)).fetchone()
        self.assertIn('commercial_execution_kind=clarification', task['note'])
        self.assertIn('commercial_products=-', task['note'])

        content_hash = row['content_hash']
        now = db.now_str()
        self.conn.execute(
            """UPDATE email_outbox SET status='scheduled',approval_status='approved',
               approved_content_hash=?,approved_at=?,approved_by='test',email_mcp_msgid=?,
               scheduled_at=?,updated_at=? WHERE id=?""",
            (content_hash, now, f'job-{email_id}', now, now, email_id),
        )
        self.conn.commit()
        sent = ERS.apply_email_result(
            self.conn, email_id,
            {
                'external_id':email_id,'msgid':f'job-{email_id}','request_hash':content_hash,
                'status':'sent','smtp_status':'sent','archive_status':'archived',
                'smtp_message_id':f'<{email_id}@example.test>','sent_at':'2026-10-04 16:00:00',
            },
        )
        self.conn.commit()
        signal = sent['opportunity_signal']
        self.assertTrue(signal['applied'])
        self.assertEqual(signal['stage_before'], 'qualified')
        self.assertEqual(signal['stage_after'], 'qualified')
        self.assertIsNone(signal['sample_tracking'])
        self.assertEqual(OPS.get_opportunity(self.conn, opp['id'])['stage'], 'qualified')
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM opportunity_samples WHERE opportunity_id=?", (opp['id'],)
        ).fetchone()[0], 0)
        self.assertEqual(self.conn.execute(
            """SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND status='open'
               AND task_type='opportunity_wait_reply'""", (opp['id'],)
        ).fetchone()[0], 1)

    def test_clarification_then_product_reply_recovers_to_direct_quote_draft(self):
        opp = self._opp([])
        first = self._seed_email_reply(
            opp['id'], 'Please quote for our antioxidant requirement.',
            actions=['quote'], products=[], suffix='5',
        )
        first_task_id = self._materialize_commercial_after_reply(opp['id'], first)
        old_get_conn = TWS.get_conn
        TWS.get_conn = lambda: db.get_conn(self.path)
        try:
            with mock.patch.object(
                OCS.QCS, 'lookup_latest', side_effect=AssertionError('clarification must not query price history')
            ), mock.patch.object(
                EAIS.AIP, 'analyze', side_effect=AssertionError('clarification must reuse saved analysis')
            ):
                drafted = TWS.process_batch(1, mode='draft')
        finally:
            TWS.get_conn = old_get_conn
        first_email_id = drafted['items'][0]['draft_mode']['outbox_id']
        first_row = self.conn.execute(
            'SELECT * FROM email_outbox WHERE id=?', (first_email_id,)
        ).fetchone()
        self.assertIn('Could you share the exact antioxidant grades', first_row['body_text'])
        now = db.now_str()
        self.conn.execute(
            """UPDATE email_outbox SET status='scheduled',approval_status='approved',
               approved_content_hash=?,approved_at=?,approved_by='test',email_mcp_msgid=?,
               scheduled_at=?,updated_at=? WHERE id=?""",
            (first_row['content_hash'], now, f'job-{first_email_id}', now, now, first_email_id),
        )
        self.conn.commit()
        sent = ERS.apply_email_result(
            self.conn, first_email_id,
            {
                'external_id':first_email_id,'msgid':f'job-{first_email_id}',
                'request_hash':first_row['content_hash'],'status':'sent','smtp_status':'sent',
                'archive_status':'archived','smtp_message_id':f'<{first_email_id}@example.test>',
                'sent_at':'2026-10-03 15:30:00',
            },
        )
        self.conn.commit()
        wait_id = sent['opportunity_signal']['wait_task_id']
        self.assertEqual(sent['opportunity_signal']['stage_after'], 'qualified')
        # The real second customer reply arrives later. Move the completed first
        # commercial task off the current-second dedupe key so the recovery path
        # is tested as a later interaction rather than an artificial same-second replay.
        self.conn.execute(
            "UPDATE tasks SET due_date='2026-10-03 15:31:00' WHERE id=?",
            (first_task_id,),
        )
        self.conn.commit()

        second = self._seed_email_reply(
            opp['id'], 'Please quote AO-1010.',
            actions=['quote'], products=['AO-1010'], suffix='6',
        )
        self.conn.execute(
            """UPDATE tasks SET status='done',processing_state='done',done_at=?,updated_at=?
               WHERE id=?""",
            (now, now, wait_id),
        )
        self.conn.commit()

        second_task_id = self._materialize_commercial_after_reply(opp['id'], second)
        assessment = OCS.assess(self.conn, opp['id'])
        self.assertEqual(assessment['status'], 'ready')
        self.assertEqual(assessment['requested_work'], ['quote'])
        self.assertEqual(assessment['products'], ['AO-1010'])
        self.assertEqual(assessment['missing_required'], [])

        lookup = {
            'ok': True, 'source_url':'https://quote.example/history',
            'quotes':{
                'AO-1010':{
                    'product':'AO-1010','price':2.95,'currency':'USD','unit':'kg',
                    'quote_mode':'FOB','destination':None,'history_id':'QH-RECOVERY',
                    'source':'quote_calculator',
                }
            },
            'missing_prices':[], 'mode_hint':'FOB', 'error':None,
        }
        old_get_conn = TWS.get_conn
        TWS.get_conn = lambda: db.get_conn(self.path)
        try:
            with mock.patch.object(OCS.QCS, 'lookup_latest', return_value=lookup) as quote_lookup, \
                 mock.patch.object(EAIS.AIP, 'analyze', side_effect=AssertionError('recovery draft must reuse saved analysis')):
                recovered = TWS.process_batch(1, mode='draft')
        finally:
            TWS.get_conn = old_get_conn
        self.assertEqual(recovered['summary']['drafts_prepared'], 1)
        recovered_item = recovered['items'][0]
        self.assertEqual(recovered_item['id'], second_task_id)
        self.assertEqual(recovered_item['planned_action']['action'], 'would_prepare_commercial_execution')
        quote_lookup.assert_called_once()
        quote_row = self.conn.execute(
            'SELECT * FROM email_outbox WHERE task_id=?', (second_task_id,)
        ).fetchone()
        self.assertIsNotNone(quote_row)
        self.assertEqual(quote_row['status'], 'awaiting_approval')
        self.assertEqual(quote_row['approval_status'], 'awaiting_approval')
        self.assertIn('AO-1010 unspecified | FOB Qingdao: USD ____/kg', quote_row['body_text'])
        self.assertIsNone(quote_row['approved_at'])
        self.assertIsNone(quote_row['scheduled_at'])
        self.assertIsNone(quote_row['sent_at'])

    def test_sample_product_from_customer_reply_is_preserved_for_tracking_even_when_opportunity_products_were_empty(self):
        opp = self._opp([])
        seeded = self._seed_email_reply(
            opp['id'], 'Please send AO-1010 sample for evaluation.',
            actions=['sample'], products=['AO-1010'], suffix='0',
        )
        task_id = self._materialize_commercial_after_reply(opp['id'], seeded)
        old_get_conn = TWS.get_conn
        TWS.get_conn = lambda: db.get_conn(self.path)
        try:
            drafted = TWS.process_batch(1, mode='draft')
        finally:
            TWS.get_conn = old_get_conn
        self.assertEqual(drafted['summary']['drafts_prepared'], 1)
        email_id = drafted['items'][0]['draft_mode']['outbox_id']
        row = self.conn.execute('SELECT * FROM email_outbox WHERE id=?', (email_id,)).fetchone()
        task = self.conn.execute('SELECT note FROM tasks WHERE id=?', (task_id,)).fetchone()
        self.assertIn('commercial_products=AO-1010', task['note'])
        self.assertIn('commercial_execution_kind=execution', task['note'])
        content_hash = row['content_hash']
        now = db.now_str()
        self.conn.execute(
            """UPDATE email_outbox SET status='scheduled',approval_status='approved',
               approved_content_hash=?,approved_at=?,approved_by='test',email_mcp_msgid=?,
               scheduled_at=?,updated_at=? WHERE id=?""",
            (content_hash, now, f'job-{email_id}', now, now, email_id),
        )
        self.conn.commit()
        sent = ERS.apply_email_result(
            self.conn, email_id,
            {
                'external_id':email_id,'msgid':f'job-{email_id}','request_hash':content_hash,
                'status':'sent','smtp_status':'sent','archive_status':'archived',
                'smtp_message_id':f'<{email_id}@example.test>','sent_at':'2026-10-04 16:30:00',
            },
        )
        self.conn.commit()
        self.assertEqual(sent['opportunity_signal']['stage_after'], 'quote_sample')
        tracking = sent['opportunity_signal']['sample_tracking']
        self.assertEqual(tracking['status'], 'awaiting_details')
        samples = self.conn.execute(
            'SELECT product_code,status FROM opportunity_samples WHERE opportunity_id=?', (opp['id'],)
        ).fetchall()
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0]['product_code'], 'AO-1010')
        self.assertEqual(samples[0]['status'], 'awaiting_details')


if __name__ == '__main__':
    unittest.main()
