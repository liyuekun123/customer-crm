import json
import os
import tempfile
import unittest

import db
from db import IdGen
from importers import common as C
import opportunity_service as OPS
import outcome_learning_service as OLS


class OutcomeLearningServiceTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix='outcome-learning-', suffix='.db')
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        self.now = '2026-10-04 09:00:00'
        self.conn.execute(
            "INSERT OR IGNORE INTO products(code,name,category,source) VALUES('AO-1010','Antioxidant 1010','ANTIOXIDANTS','test')"
        )
        self.conn.execute(
            """INSERT OR IGNORE INTO discovery_products(
                 product_code,category,exact_keywords_json,generic_keywords_json,
                 application_keywords_json,buyer_type_keywords_json,negative_keywords_json,is_active
               ) VALUES('AO-1010','ANTIOXIDANTS','[]','[]','[]','[]','[]',1)"""
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _candidate(self, cid, customer_id, *, country='India', source='web_alpha', company_type='converter'):
        self.conn.execute(
            """INSERT INTO customers(id,name,status,country,created_at,updated_at)
               VALUES(?,?,?,?,?,?)""",
            (customer_id, f'{cid} Customer', '跟进中', country, self.now, self.now),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,country,target_country,company_type,buyer_fit,
                 country_validation_status,discovery_status,total_score,crm_customer_id,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                cid, f'{cid} Co', cid.lower(), country, country, company_type, 'target_buyer',
                'confirmed', 'promoted_to_crm', 75, customer_id, self.now, self.now,
            ),
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,evidence_type,source_url,raw_text,confidence,created_at
               ) VALUES(?,?,?,?,?,?,?)""",
            (f'PEV-{cid}', cid, 'web_search_result', 'https://source.example', json.dumps({'provider': source}), 0.9, self.now),
        )
        self.conn.execute(
            """INSERT INTO prospect_product_matches(
                 id,candidate_id,product_code,match_type,match_score,reason,evidence_count,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            (f'PM-{cid}', cid, 'AO-1010', 'strong', 40, 'AO-1010 match', 1, self.now, self.now),
        )
        self.conn.commit()

    def _sent_email_and_reply(self, customer_id, *, role_class='采购', task_type='first_touch'):
        contact_id = f'CON-{customer_id}'
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,role_class,email,is_primary,is_do_not_send,verify_result
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            (contact_id, customer_id, 'Buyer', 'Procurement Manager', role_class, f'{customer_id.lower()}@example.com', 1, 0, '通过'),
        )
        task_id = f'TSK-{customer_id}'
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,priority,status,is_send,task_type,
                 processing_state,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (task_id, customer_id, 'Customer outreach', self.now, 'action', 'A', 'done', 1, task_type, 'done', self.now, self.now),
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,contact_id,task_id,to_addr,subject,body_text,status,
                 approval_status,content_hash,sent_at,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                f'EML-{customer_id}', customer_id, contact_id, task_id,
                f'{customer_id.lower()}@example.com', 'AO-1010', 'Offer', 'sent',
                'approved', f'hash-{customer_id}', self.now, self.now, self.now,
            ),
        )
        event_id = C.add_event(
            self.conn, IdGen(self.conn, 'events', 'EVT'), customer_id,
            channel='email', direction='in', event_type='客户回复',
            occurred_at_bj='2026-10-04 10:00:00', body='Please quote AO-1010.',
            source='test', contact_id=contact_id,
        )
        self.conn.execute(
            """INSERT INTO email_inbound(
                 id,imap_folder,imap_uidvalidity,imap_uid,message_id_norm,references_json,
                 from_addr,to_json,cc_json,subject,body_text,attachments_json,received_at_bj,
                 kind,match_status,customer_id,contact_id,event_id,created_at,updated_at
               ) VALUES(?,?,?,?,?,'[]',?,'[]','[]','Re: AO-1010','Please quote AO-1010.','[]',?,
                        'reply','applied',?,?,?,?,?)""",
            (
                f'INB-{customer_id}', 'INBOX', '1', f'UID-{customer_id}', f'<{customer_id}@example.test>',
                f'{customer_id.lower()}@example.com', '2026-10-04 10:00:00',
                customer_id, contact_id, event_id, self.now, self.now,
            ),
        )
        self.conn.commit()
        return contact_id, task_id, event_id

    def test_candidate_fact_unifies_source_channel_role_product_and_v3_outcomes_read_only(self):
        self._candidate('PRO-OL-1', 'CUS-OL-1', source='web_alpha')
        self._sent_email_and_reply('CUS-OL-1', role_class='采购', task_type='first_touch')
        opp = OPS.create_opportunity(
            self.conn, 'CUS-OL-1', source_candidate_id='PRO-OL-1',
            title='AO project', stage='trial', product_codes=['AO-1010'],
            application='PP masterbatch', actor='test',
        )
        self.conn.execute(
            """INSERT INTO quotes(
                 id,customer_id,opportunity_id,product_code,price,currency,unit,created_at
               ) VALUES('QUO-OL-1','CUS-OL-1',?,'AO-1010',2.95,'USD','kg',?)""",
            (opp['id'], self.now),
        )
        self.conn.execute(
            """INSERT INTO opportunity_samples(
                 id,opportunity_id,customer_id,product_code,status,created_at,updated_at
               ) VALUES('SMP-OL-1',?,'CUS-OL-1','AO-1010','delivered',?,?)""",
            (opp['id'], self.now, self.now),
        )
        self.conn.commit()
        before_changes = self.conn.execute('SELECT COUNT(*) FROM change_log').fetchone()[0]

        fact = OLS.candidate_fact(self.conn, 'PRO-OL-1')

        self.assertEqual(fact['source_primary']['source_key'], 'web_alpha')
        self.assertEqual(fact['country'], 'India')
        self.assertEqual(fact['products'], ['AO-1010'])
        self.assertEqual(fact['applications'], ['PP masterbatch'])
        self.assertIn('email', fact['channels'])
        self.assertIn('procurement', fact['contact_roles'])
        self.assertIn('first_touch', fact['message_intents'])
        self.assertTrue(fact['milestones']['contacted'])
        self.assertTrue(fact['milestones']['replied'])
        self.assertTrue(fact['milestones']['quoted'])
        self.assertTrue(fact['milestones']['sampled'])
        self.assertTrue(fact['milestones']['trial'])
        self.assertFalse(fact['milestones']['won'])
        self.assertEqual(fact['highest_positive_milestone'], 'trial')
        self.assertTrue(fact['read_only'])
        self.assertFalse(fact['strategy_mutation_allowed'])
        after_changes = self.conn.execute('SELECT COUNT(*) FROM change_log').fetchone()[0]
        self.assertEqual(after_changes, before_changes)

    def test_unlinked_customer_win_and_quote_are_reported_as_fallback_but_not_credited_to_candidate(self):
        self._candidate('PRO-OL-2', 'CUS-OL-2', source='web_alpha')
        self._sent_email_and_reply('CUS-OL-2')
        unlinked = OPS.create_opportunity(
            self.conn, 'CUS-OL-2', title='Unlinked project', stage='negotiating',
            product_codes=['AO-1010'], application='Cable', actor='test',
        )
        OPS.update_opportunity(self.conn, unlinked['id'], {'stage': 'won'}, actor='test', reason='won but not source-linked')
        self.conn.execute(
            """INSERT INTO quotes(id,customer_id,opportunity_id,product_code,price,currency,unit,created_at)
               VALUES('QUO-OL-2','CUS-OL-2',?,'AO-1010',3.05,'USD','kg',?)""",
            (unlinked['id'], self.now),
        )
        self.conn.execute("UPDATE customers SET status='成交' WHERE id='CUS-OL-2'")
        self.conn.commit()

        fact = OLS.candidate_fact(self.conn, 'PRO-OL-2')
        self.assertEqual(fact['strict_opportunity_ids'], [])
        self.assertFalse(fact['milestones']['quoted'])
        self.assertFalse(fact['milestones']['won'])
        self.assertTrue(fact['customer_level_fallback']['quoted_any'])
        self.assertTrue(fact['customer_level_fallback']['won_legacy'])
        self.assertIn('source_candidate_id', fact['attribution_policy'])

    def test_snapshot_aggregates_dimensions_and_filters_without_strategy_mutation(self):
        self._candidate('PRO-OL-A', 'CUS-OL-A', country='India', source='web_alpha', company_type='converter')
        self._sent_email_and_reply('CUS-OL-A', role_class='采购', task_type='first_touch')
        opp_a = OPS.create_opportunity(
            self.conn, 'CUS-OL-A', source_candidate_id='PRO-OL-A',
            title='India AO project', stage='trial', product_codes=['AO-1010'],
            application='PP masterbatch', actor='test',
        )
        self.conn.execute(
            "INSERT INTO quotes(id,customer_id,opportunity_id,product_code,price,currency,created_at) VALUES('QUO-OL-A','CUS-OL-A',?,'AO-1010',2.9,'USD',?)",
            (opp_a['id'], self.now),
        )

        self._candidate('PRO-OL-B', 'CUS-OL-B', country='Vietnam', source='web_beta', company_type='distributor')
        # Promoted but no real contact/reply/opportunity outcome.
        self.conn.commit()
        before = {
            'candidates': self.conn.execute('SELECT COUNT(*) FROM prospect_candidates').fetchone()[0],
            'outboxes': self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],
            'changes': self.conn.execute('SELECT COUNT(*) FROM change_log').fetchone()[0],
        }

        snap = OLS.snapshot(self.conn)
        self.assertEqual(snap['fact_count'], 2)
        self.assertEqual(snap['totals']['prospects'], 2)
        self.assertEqual(snap['totals']['contacted'], 1)
        self.assertEqual(snap['totals']['replied'], 1)
        self.assertEqual(snap['totals']['quoted'], 1)
        self.assertEqual(snap['totals']['trial'], 1)
        by_source = {x['value']: x for x in snap['dimensions']['source']}
        self.assertEqual(by_source['web_alpha']['replied'], 1)
        self.assertEqual(by_source['web_beta']['contacted'], 0)
        by_country = {x['value']: x for x in snap['dimensions']['country']}
        self.assertEqual(by_country['India']['trial'], 1)
        self.assertEqual(by_country['Vietnam']['trial'], 0)
        by_channel = {x['value']: x for x in snap['dimensions']['outreach_channel']}
        self.assertEqual(by_channel['email']['prospects'], 1)
        self.assertTrue(snap['read_only'])
        self.assertFalse(snap['strategy_mutation_allowed'])

        india = OLS.snapshot(self.conn, country='India')
        self.assertEqual(india['fact_count'], 1)
        self.assertEqual(india['facts'][0]['candidate_id'], 'PRO-OL-A')
        product = OLS.snapshot(self.conn, product_code='AO-1010')
        self.assertEqual(product['fact_count'], 2)
        after = {
            'candidates': self.conn.execute('SELECT COUNT(*) FROM prospect_candidates').fetchone()[0],
            'outboxes': self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],
            'changes': self.conn.execute('SELECT COUNT(*) FROM change_log').fetchone()[0],
        }
        self.assertEqual(after, before)


if __name__ == '__main__':
    unittest.main()
