"""Synthetic mail + temporary CRM/knowledge only; no email, real web or model calls."""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

import db
import customer_knowledge_projection as PROJECTION
import customer_knowledge_service as KNOWLEDGE
import email_inquiry_intake_service as INTAKE
import email_reply_service as ERS
import email_ai_sync as SYNC
import multi_sales_provider_attribution_m709 as EXECUTION_SOURCE
import email_ai_service as AIS
import luoke_business_context as LBC
import inquiry_safe_fetch as FETCH


class InquiryIntakeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / 'crm.db')
        self.knowledge = Path(self.temp.name) / 'knowledge.db'
        with sqlite3.connect(self.knowledge) as k:
            k.executescript(PROJECTION.SCHEMA)
        self.conn = db.get_conn(self.path)
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.conn.executescript('''
          CREATE TABLE lanjing_company_configuration(company_id TEXT PRIMARY KEY,sender_email TEXT);
          INSERT INTO lanjing_company_configuration VALUES('LANJING','alex@lanjingchemical.com');
          CREATE TABLE lanjing_history_links(lanjing_customer_id TEXT,legacy_customer_id TEXT);
        ''')
        for ctx in (patch.object(LBC, 'PUBLIC_BRAND', 'lanjing'),
                    patch.object(LBC, 'COMPANY', {**LBC.COMPANY, 'sender_email': 'alex@lanjingchemical.com', 'short_name': 'Qingdao Lanjing Chemical'}),
                    patch.object(LBC, 'EMAIL_SIGNATURE_TEXT', LBC._LANJING_EMAIL_SIGNATURE_TEXT),
                    patch.object(LBC, 'EMAIL_SIGNATURE_HTML', LBC._LANJING_EMAIL_SIGNATURE_HTML),
                    patch.object(KNOWLEDGE, 'TARGET_FILE', self.knowledge),
                    patch.dict(os.environ, {'CRM_ACTIVE_COMPANY': 'LANJING'})):
            ctx.start(); self.addCleanup(ctx.stop)
        self.researcher = Mock(return_value={
            'ok': True, 'status': 'general_contact_only',
            'official_evidence': [{'source_url': 'https://polymer.example/about',
                                  'excerpt': 'Polymer Example Ltd is an India-based compounder.'}],
            'created_count': 0, 'errors': []})
        self.classifier = Mock(return_value=self.classification())

    @staticmethod
    def classification(**fields):
        return {**{'decision': 'inquiry', 'confidence': .97,
            'company_name': 'Polymer Example Ltd',
            'company_name_quote': 'Polymer Example Ltd',
            'country': 'India', 'country_quote': 'India',
            'evidence_quote': 'Please quote AO-168 for our production.', 'summary': '采购询盘'}, **fields}

    def incoming(self, uid='1', sender='buyer@polymer.example', **fields):
        return ERS.ingest_reply(self.conn, {
            'folder': 'INBOX', 'imap_uidvalidity': '42', 'uid': uid,
            'message_id': f'<inquiry-{uid}@polymer.example>',
            'kind': 'reply', 'from_addr': sender, 'from_name': 'Buyer',
            'to': ['alex@lanjingchemical.com'],
            'subject': 'Additive inquiry',
            'body_text': 'Polymer Example Ltd, India\nPlease quote AO-168 for our production.',
            'received_at_bj': '2026-10-21 09:00:00', **fields})['id']

    def process(self, inbound_id):
        return INTAKE.process_one(self.conn, inbound_id,
                                  classifier=self.classifier, researcher=self.researcher)

    def no_outbound(self):
        for table in ('email_outbox', 'whatsapp_outbox', 'quotes', 'opportunity_samples'):
            self.assertEqual(self.conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], 0)

    def test_new_inquiry_creates_customer_research_event_task_no_send_and_idempotent(self):
        iid = self.incoming(); self.conn.commit()
        result = self.process(iid)
        self.assertEqual(result['state'], 'ready')
        self.assertEqual(self.process(iid)['state'], 'ready')
        self.classifier.assert_called_once(); self.researcher.assert_called_once()
        customer = dict(self.conn.execute('SELECT * FROM customers').fetchone())
        self.assertEqual(customer['name'], 'Polymer Example Ltd')
        self.assertIsNone(customer['first_touch_at'])
        self.assertIn('https://polymer.example/about', customer['profile_md'])
        self.assertEqual(self.conn.execute('SELECT count(*) FROM events').fetchone()[0], 1)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM tasks').fetchone()[0], 1)
        inbound = dict(self.conn.execute('SELECT * FROM email_inbound').fetchone())
        self.assertEqual(inbound['match_status'], 'applied')
        self.assertEqual(inbound['id'], iid)
        contact = dict(self.conn.execute('SELECT * FROM contacts').fetchone())
        self.assertEqual(contact['email_status'], 'unknown')
        self.assertEqual(contact['is_primary'], 0)
        self.no_outbound()

    def test_same_company_second_sender_dedupes(self):
        self.process(self.incoming())
        self.process(self.incoming('2', 'purchasing@polymer.example'))
        self.assertEqual(self.conn.execute('SELECT count(*) FROM customers').fetchone()[0], 1)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM events').fetchone()[0], 2)

    def test_safe_inquiry_enters_original_ai_and_approval_queue_not_send(self):
        iid = self.incoming()
        self.process(iid)
        with patch.object(AIS.AIP, 'analyze', return_value={
            'summary': '新采购询盘', 'intent': '其他', 'requested_products': [],
            'requested_actions': ['other'], 'questions': [],
            'suggested_next_step': '人工审批前确认应用和采购时间',
            'suggested_reply_subject': 'Re: Additive inquiry',
            'suggested_reply_body': 'Thank you for your inquiry. Could you confirm the application and expected purchase timing?',
            'confidence': .95, 'risk_flags': []}):
            result = AIS.analyze_inbound(self.conn, iid, create_draft=True)
        self.assertEqual(result['status'], 'analyzed', result)
        row = dict(self.conn.execute('SELECT * FROM email_outbox').fetchone())
        self.assertEqual(row['status'], 'awaiting_approval')
        self.assertTrue(row['send_at_beijing'])
        self.assertEqual(row['reply_to_inbound_id'], iid)
        self.assertIn('Please quote AO-168', row['body_text'])
        self.assertIn('lanjingchemical.com', row['body_text'])
        self.assertNotIn('luokechem.com', row['body_text'])
        self.assertIsNone(row['sent_at'])
        self.assertIsNone(self.conn.execute('SELECT first_touch_at FROM customers').fetchone()[0])

    def test_public_mail_ai_analysis_visible_and_internal_review_only(self):
        iid = self.incoming(sender='buyer@gmail.com')
        self.process(iid)
        with patch.object(AIS.AIP, 'analyze', return_value={
            'summary': '真实询盘，身份待核实', 'intent': '其他', 'requested_products': [],
            'requested_actions': [], 'questions': [],
            'suggested_reply_subject': 'Re: Additives', 'suggested_reply_body': 'Thank you for your inquiry.',
            'confidence': .95, 'risk_flags': []}):
            result = AIS.analyze_inbound(self.conn, iid)
        self.assertEqual(result['status'], 'needs_review')
        # Same current policy as test_lanjing_quote_preparation:
        # uncertain identity may be reviewed internally, never auto-approved/sent.
        row=self.conn.execute("SELECT * FROM email_outbox").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["status"],"awaiting_approval")
        self.assertEqual(row["approval_status"],"awaiting_approval")
        self.assertEqual(row["reply_to_inbound_id"],iid)
        self.assertIsNone(row["sent_at"])
        for table in ("whatsapp_outbox","quotes","opportunity_samples"):
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM "+table).fetchone()[0],0)

    def test_explicit_restricted_destination_never_enters_auto_development(self):
        iid = self.incoming(body_text='Polymer Example Ltd, India\nPlease quote AO-168 for our production. Ship to Russia.')
        self.assertEqual(self.process(iid)['state'], 'needs_review')
        self.assertEqual(self.conn.execute('SELECT count(*) FROM customers').fetchone()[0], 0)
        self.researcher.assert_not_called(); self.no_outbound()

    def test_public_mail_genuine_inquiry_is_provisional_and_ai_held(self):
        iid = self.incoming(sender='buyer@gmail.com')
        result = self.process(iid)
        self.assertEqual(result['state'], 'needs_review')
        self.researcher.assert_not_called()
        inbound, context = AIS.build_context(self.conn, iid)
        self.assertTrue(context['deterministic_restrictions'])
        self.assertEqual(inbound['match_status'], 'applied')
        self.assertEqual(self.conn.execute('SELECT count(*) FROM customers').fetchone()[0], 1)
        self.no_outbound()

    def test_marketing_does_not_create_customer(self):
        self.classifier.return_value = self.classification(decision='marketing')
        self.assertEqual(self.process(self.incoming())['state'], 'not_inquiry')
        self.assertEqual(self.conn.execute('SELECT count(*) FROM customers').fetchone()[0], 0)
        self.researcher.assert_not_called(); self.no_outbound()

    def test_unsubstantiated_identity_or_inquiry_needs_review(self):
        for field, value in [('company_name', 'Invented Entity'), ('evidence_quote', 'invented inquiry'), ('confidence', .6)]:
            self.classifier.return_value = self.classification(**{field: value})
            self.assertEqual(self.process(self.incoming(field))['state'], 'needs_review')
        self.assertEqual(self.conn.execute('SELECT count(*) FROM customers').fetchone()[0], 0)

    def test_truncated_or_machine_mail_never_classified(self):
        self.assertEqual(self.process(self.incoming(body_truncated=True))['state'], 'needs_review')
        self.assertEqual(self.process(self.incoming('2', kind='mailbox_only'))['state'], 'skipped')
        self.classifier.assert_not_called()

    def test_historical_personal_sender_maps_to_existing_restricted_target(self):
        self.conn.execute("INSERT INTO customers(id,name,excluded,owner_user_id) VALUES('CUS-0123','Historical Target',1,'usr_alex')")
        self.conn.execute("INSERT INTO lanjing_history_links VALUES('CUS-0123','CUS-0456')")
        with sqlite3.connect(self.knowledge) as k:
            k.execute("INSERT INTO customer_identity(identity_id,legacy_customer_id,name,normalized_name) VALUES('KID:CUS-0456','CUS-0456','Historical Target','historicaltarget')")
            k.execute("INSERT INTO contact_identity(identity_id,customer_identity_id,legacy_contact_id,business_email) VALUES('KID:CON-0123','KID:CUS-0456','CON-0123','oldbuyer@gmail.com')")
        iid = self.incoming(sender='oldbuyer@gmail.com')
        with self.assertRaisesRegex(ValueError, '负责人|排除'):
            self.process(iid)
        self.classifier.assert_not_called(); self.researcher.assert_not_called()
        self.assertEqual(self.conn.execute('SELECT count(*) FROM customers').fetchone()[0], 1)
        self.no_outbound()

    def test_same_name_different_domain_never_auto_merged(self):
        self.conn.execute("INSERT INTO customers(id,name,norm_name,domain) VALUES('CUS-0042','Polymer Example Ltd',?,'other.example')", (INTAKE.C.norm_name('Polymer Example Ltd'),))
        with self.assertRaisesRegex(ValueError, 'same-name'):
            self.process(self.incoming())
        self.researcher.assert_not_called()

    def test_ambiguous_domain_never_creates_or_attaches(self):
        for iid in ('CUS-0001', 'CUS-0002'):
            self.conn.execute("INSERT INTO customers(id,name,domain) VALUES(?,?,'polymer.example')", (iid, iid))
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            self.process(self.incoming())
        self.classifier.assert_not_called(); self.no_outbound()

    def test_research_failure_resumes_same_customer_without_duplicate_event(self):
        self.researcher.return_value = {'official_evidence': [], 'errors': ['network unavailable']}
        iid = self.incoming()
        self.assertEqual(self.process(iid)['state'], 'research_failed')
        self.researcher.return_value = {'official_evidence': [{'source_url': 'https://polymer.example', 'excerpt': 'Polymer Example Ltd public evidence'}]}
        self.assertEqual(self.process(iid)['state'], 'ready')
        self.assertEqual(self.conn.execute('SELECT count(*) FROM customers').fetchone()[0], 1)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM events').fetchone()[0], 1)
        self.classifier.assert_called_once()

    def test_unknown_country_is_not_inferred_and_blocks_draft(self):
        self.classifier.return_value = self.classification(country='Russia', country_quote='nonexistent quote')
        iid = self.incoming()
        self.process(iid)
        _, context = AIS.build_context(self.conn, iid)
        self.assertIsNone(context['customer']['country'])
        self.assertIn('新询盘客户国家尚未确认', context['deterministic_restrictions'])

    def test_queue_retry_cap(self):
        iid = self.incoming(); self.conn.commit()
        INTAKE._state(self.conn, iid, 'failed', 'network')
        self.conn.execute('UPDATE email_inquiry_intake SET attempts=3'); self.conn.commit()
        with patch.object(INTAKE, 'process_one') as process:
            result = INTAKE.sync_once(lambda: db.get_conn(self.path))
        self.assertEqual(result['checked'], 0); process.assert_not_called()

    def test_unverified_receiving_mailbox_rejected_before_classification(self):
        iid=self.incoming('u1')
        self.conn.execute("UPDATE email_inbound SET to_json='[]' WHERE id=?",(iid,))
        self.conn.commit()
        with self.assertRaisesRegex(ValueError,'To/CC|收件'):
            self.process(iid)
        self.classifier.assert_not_called()
        self.researcher.assert_not_called()
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM customers').fetchone()[0],0)
        self.no_outbound()

    def test_recipient_changed_during_provider_rejects_stale_classification(self):
        iid=self.incoming('u2')
        self.conn.commit()
        def change_recipient(_):
            self.conn.execute("""UPDATE email_inbound
                SET to_json='["unrelated@example.test"]' WHERE id=?""",(iid,))
            self.conn.commit()
            return self.classification()
        self.classifier.side_effect=change_recipient
        with self.assertRaisesRegex(ValueError,'变更|匹配'):
            self.process(iid)
        self.classifier.assert_called_once()
        self.researcher.assert_not_called()
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM customers').fetchone()[0],0)
        self.no_outbound()

    def test_personal_mailbox_new_inquiry_creates_only_its_own_customer(self):
        self.conn.execute("""INSERT INTO crm_users(id,username,display_name,role,status)
            VALUES('usr_synthetic_sales','sales@example.test','Synthetic Sales',
                   'sales','active')""")
        self.conn.execute("""INSERT INTO channel_accounts(
            id,company_id,channel,address_normalized,verification_status,enabled)
            VALUES('MAIL-SYN','LANJING','email','sales@example.test','verified',1)""")
        self.conn.execute("""INSERT INTO user_channel_bindings(
            user_id,account_id,permission,is_default,active)
            VALUES('usr_synthetic_sales','MAIL-SYN','owner',1,1)""")
        iid=self.incoming('personal',to=['sales@example.test'])
        self.conn.execute("""UPDATE email_inbound SET mailbox_account_id='MAIL-SYN'
            WHERE id=?""",(iid,))
        self.conn.commit()
        observed=[]
        def scoped_classifier(context):
            observed.append(EXECUTION_SOURCE.audit_value(
                context,task_name="classify_inbound_inquiry_v1"))
            return self.classification()
        self.classifier.side_effect=scoped_classifier
        result=self.process(iid)
        self.assertEqual(result['state'],'ready')
        self.assertEqual(observed[0]["actor_user_id"],"usr_synthetic_sales")
        self.assertEqual(observed[0]["mailbox_account_id"],"MAIL-SYN")
        self.assertEqual(observed[0]["trigger"],"inquiry_intake_workflow")
        self.assertEqual(EXECUTION_SOURCE.audit_value({"inbound_id":iid})
                         ["status"],"unattributed")
        owner=self.conn.execute(
            'SELECT owner_user_id FROM customers').fetchone()[0]
        self.assertEqual(owner,'usr_synthetic_sales')
        self.no_outbound()

    def test_existing_other_employee_customer_never_claimed_by_inquiry(self):
        self.conn.execute("""INSERT INTO crm_users(id,username,display_name,role,status)
            VALUES('usr_other','other@example.test','Other','sales','active')""")
        self.conn.execute("""INSERT INTO customers(id,name,domain,owner_user_id)
            VALUES('CUS-OTHER','Other Polymer','polymer.example','usr_other')""")
        iid=self.incoming('other')
        with self.assertRaisesRegex(ValueError,'负责人'):
            self.process(iid)
        self.classifier.assert_not_called()
        self.researcher.assert_not_called()
        self.assertEqual(self.conn.execute('SELECT count(*) FROM customers').fetchone()[0],1)

    def test_unrelated_domain_evidence_does_not_make_customer_ready(self):
        self.researcher.return_value = {'official_evidence': [{'source_url': 'https://polymer.example', 'excerpt': 'Free webmail provider'}]}
        iid = self.incoming()
        self.assertEqual(self.process(iid)['state'], 'needs_review')
        _, context = AIS.build_context(self.conn, iid)
        self.assertTrue(context['deterministic_restrictions'])
        self.no_outbound()

    def test_rematch_rejects_wrong_transport_or_machine(self):
        iid = self.incoming(kind='mailbox_only'); self.conn.commit()
        item = {'uid': '1', 'imap_uidvalidity': '42', 'kind': 'mailbox_only'}
        with self.assertRaises(ValueError):
            ERS.ingest_reply(self.conn, item, rematch_id=iid)


class InquiryFetchAndWorkerTests(unittest.TestCase):
    def test_provider_child_has_no_external_action_tools(self):
        args = INTAKE.AIP._semantic_only_cli_args()
        self.assertIn('--ignore-user-config', args)
        for feature in ('apps', 'plugins', 'browser_use', 'browser_use_external', 'shell_tool', 'multi_agent'):
            self.assertIn(['--disable', feature], [args[i:i+2] for i in range(len(args)-1)])
    def test_private_and_mixed_dns_are_rejected(self):
        for addresses in (['127.0.0.1'], ['169.254.169.254'], ['10.0.0.1'], ['8.8.8.8', '::1']):
            with patch.object(FETCH.socket, 'getaddrinfo', return_value=[(2, 1, 6, '', (x, 443)) for x in addresses]):
                with self.assertRaises(ValueError): FETCH.public_addresses('customer.example')

    def test_local_and_ip_urls_rejected(self):
        for url in ('http://127.0.0.1/', 'https://localhost/', 'https://private.local/', 'file:///etc/passwd', 'https://user:pass@public.example/'):
            with self.assertRaises(ValueError): FETCH.fetch_html(url)

    def test_pin_keeps_original_tls_hostname(self):
        raw = Mock()
        with patch.object(FETCH.socket, 'create_connection', return_value=raw) as connect:
            connection = FETCH._PinnedHTTPS('customer.example', '8.8.8.8')
            connection._context = Mock()
            connection.connect()
        connect.assert_called_once_with(('8.8.8.8', 443), timeout=12)
        connection._context.wrap_socket.assert_called_once_with(raw, server_hostname='customer.example')

    def test_scope_is_exact_and_global_pause_not_overridden(self):
        values = {'CRM_LANJING_REPLY_AI_ENABLED': '1', 'CRM_ACTIVE_COMPANY': 'LANJING',
                  'CRM_DB': str(SYNC.SCOPE.LANJING_DB), 'CRM_OUTBOUND_BRAND': 'lanjing',
                  'CRM_MAILBOX_ID': 'alex@lanjingchemical.com'}
        with patch.dict(os.environ, values), patch.object(SYNC, '_ENABLED', True), patch.object(SYNC.RUNTIME_CONTROL, 'automation_enabled', return_value=False):
            self.assertTrue(SYNC.background_authorized())
            with patch.dict(os.environ, {'CRM_DB': str(SYNC.SCOPE.LUOKE_DB)}):
                self.assertFalse(SYNC.background_authorized())
            with patch.dict(os.environ, {'CRM_LANJING_REPLY_AI_ENABLED': '0'}):
                self.assertFalse(SYNC.background_authorized())


if __name__ == '__main__': unittest.main()
