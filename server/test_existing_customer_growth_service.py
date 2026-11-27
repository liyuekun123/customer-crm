import os
import tempfile
import unittest

import db
import existing_customer_growth_service as G
import task_work_service as TWS


class ExistingCustomerGrowthTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="retained-growth-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,lifecycle_state,excluded,created_at,updated_at)
               VALUES('CUS-G','Fixture Existing Customer','已回复','engaged',0,?,?)""",
            (now,now),
        )
        for code, applications in (
            ("AO-B215", "配比 AO-168:AO-1010=2:1"),
            ("AO-168", None),
            ("AO-1010", None),
            ("AO-1076", None),
        ):
            self.conn.execute(
                "INSERT INTO products(code,name,category,applications,source) VALUES(?,?, '抗氧剂',?,'fixture')",
                (code,code,applications),
            )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        os.unlink(self.path)

    def quote(self, code="AO-B215", sent=False):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,subject,created_at)
               VALUES('EVT-Q','CUS-G','email','out','报价','Fixture quotation',?)""",(now,))
        self.conn.execute(
            """INSERT INTO quotes(id,customer_id,event_id,product_code,created_at)
               VALUES('QUO-G','CUS-G','EVT-Q',?,?)""",(code,now))
        if sent:
            self.conn.execute(
                """INSERT INTO email_outbox(id,customer_id,to_addr,status,crm_event_id,
                           sent_at,created_at,updated_at)
                   VALUES('EML-G','CUS-G','buyer@example.invalid','sent','EVT-Q',?,?,?)""",
                (now,now,now),
            )

    def test_quote_recorded_is_not_sent_or_order(self):
        self.quote()
        p = G.project_customer(self.conn,'CUS-G')
        item = p['product_footprint'][0]
        self.assertEqual(item['code'],'AO-B215')
        self.assertEqual(item['strongest_kind'],'quote_recorded')
        self.assertFalse(p['purchase_history_known'])
        self.assertEqual(len(p['cross_sell_review_candidates']),2)
        self.assertEqual([c['code'] for c in p['cross_sell_review_candidates']],
                         ['AO-1010','AO-168'])
        self.assertTrue(all(c['can_prepare_outreach'] is False
                            and c['customer_demand_confirmed'] is False
                            for c in p['cross_sell_review_candidates']))
        self.assertNotIn('AO-1076',[x['code'] for x in p['cross_sell_review_candidates']])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM tasks').fetchone()[0],0)

    def test_confirmed_sent_quote_changes_label_but_not_purchase(self):
        self.quote(sent=True)
        p = G.project_customer(self.conn,'CUS-G')
        self.assertEqual(p['product_footprint'][0]['strongest_kind'],'quote_sent')
        self.assertFalse(p['purchase_history_known'])
        self.assertFalse(p['revenue_known'])
        self.assertTrue(p['no_send'])

    def test_current_commercial_opportunity_defers_growth_actions(self):
        self.quote(sent=True)
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO sales_opportunities(
                 id,customer_id,title,stage,priority,created_at,updated_at)
               VALUES('OPP-G','CUS-G','Quote test','quote_sample','high',?,?)""",
            (now,now),
        )
        p=G.project_customer(self.conn,'CUS-G')
        self.assertEqual(p['growth_actions_deferred_reason'],'active_commercial_opportunity')
        self.assertEqual(p['internal_action_candidates'],[])
        self.assertEqual(len(p['cross_sell_review_candidates']),2)
        s=G.summary(self.conn)
        self.assertEqual(s['accounts_with_review_candidates'],0)
        self.assertEqual(s['accounts_with_commercial_evidence'],1)

    def test_disabled_customer_never_has_growth_actions(self):
        self.quote(sent=True)
        self.conn.execute("UPDATE customers SET excluded=1,lifecycle_state='do_not_contact' WHERE id='CUS-G'")
        p=G.project_customer(self.conn,'CUS-G')
        self.assertTrue(p['restricted'])
        self.assertEqual(p['cross_sell_review_candidates'],[])
        self.assertEqual(p['internal_action_candidates'],[])
        self.assertEqual(G.summary(self.conn)['items'],[])

    def test_contact_roles_distinguish_unknown_and_disabled_routes(self):
        self.quote()
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,role,role_class,email,is_do_not_send)
               VALUES('CON-1','CUS-G','Procurement Manager',NULL,'buyer@example.invalid',1)"""
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,role,role_class,email,is_do_not_send)
               VALUES('CON-2','CUS-G','Sales Department',NULL,'sales@example.invalid',0)"""
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,role,role_class,email,is_do_not_send)
               VALUES('CON-3','CUS-G','R&D Engineer',NULL,'rd@example.invalid',0)"""
        )
        p=G.project_customer(self.conn,'CUS-G')
        roles={r['role']:r for r in p['contact_coverage']['roles']}
        self.assertEqual(roles['procurement']['known_contacts'],1)
        self.assertEqual(roles['procurement']['usable_contacts'],0)
        self.assertEqual(roles['technical']['usable_contacts'],1)
        self.assertEqual(p['contact_coverage']['role_unknown'],1)
        self.assertEqual(p['contact_coverage']['route_eligible'],2)
        self.assertTrue(all(a['is_send'] is False for a in p['internal_action_candidates']))

    def test_ai_product_analysis_requires_literal_customer_mention(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,
                        subject,body,occurred_at_bj,created_at)
               VALUES('E-REQ','CUS-G','email','in','客户回复',
                      'Inquiry','Please quote AO-168.',?,?)""",(now,now))
        self.conn.execute(
            """INSERT INTO email_inbound(
                  id,imap_folder,imap_uidvalidity,imap_uid,message_id_norm,
                  references_json,from_addr,to_json,cc_json,subject,body_text,
                  attachments_json,received_at_bj,kind,match_status,
                  customer_id,event_id,created_at,updated_at
               ) VALUES('INB-1','INBOX','1','100','<fixture@example.invalid>',
                        '[]','buyer@example.invalid','[]','[]','Inquiry',
                        'Please quote AO-168.','[]',?,'reply','applied',
                        'CUS-G','E-REQ',?,?)""",
            (now,now,now),
        )
        self.conn.execute(
            """INSERT INTO email_reply_analysis(id,inbound_id,customer_id,event_id,
                        provider,prompt_version,input_hash,status,confidence,
                        requested_products_json,created_at,updated_at)
               VALUES('AI-1','INB-1','CUS-G','E-REQ','fixture','v1','hash1',
                      'analyzed',0.96,?, ?,?)""",
            ('["AO-168","AO-1076"]',now,now),
        )
        p=G.project_customer(self.conn,'CUS-G')
        self.assertEqual([x['code'] for x in p['product_footprint']],['AO-168'])
        self.assertEqual(p['product_footprint'][0]['strongest_kind'],'customer_requested')
        self.assertNotIn('AO-1076',[x['code'] for x in p['product_footprint']])

    def test_background_growth_materializes_one_internal_review_idempotently(self):
        self.quote(sent=True)
        preview = G.preview_internal_tasks(self.conn)
        self.assertEqual(len(preview['items']),1)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM tasks').fetchone()[0],0)
        out = G.reconcile_internal_tasks(self.conn,limit=2,actor='test')
        self.assertEqual(out['created_count'],1)
        row = self.conn.execute(
            """SELECT task_type,is_send,requires_approval,auto_policy,note
               FROM tasks WHERE id=?""", (out['created'][0]['task_id'],)
        ).fetchone()
        self.assertEqual(row['task_type'],'existing_customer_technical_fit_review')
        self.assertEqual(row['is_send'],0)
        self.assertEqual(row['requires_approval'],0)
        self.assertEqual(row['auto_policy'],'human_review')
        task=dict(self.conn.execute('SELECT * FROM tasks WHERE id=?',
                                    (out['created'][0]['task_id'],)).fetchone())
        classification=TWS.classify_task(task)
        self.assertEqual(classification['inferred_task_type'],'human_only')
        self.assertTrue(classification['structured_rule_valid'])
        self.assertIn('growth_evidence_key=',row['note'])
        self.assertEqual(G.reconcile_internal_tasks(self.conn,limit=2)['created_count'],0)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM tasks').fetchone()[0],1)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],1)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM whatsapp_outbox').fetchone()[0],0)

    def test_never_background_materializes_while_critical_opportunity_is_open(self):
        self.quote(sent=True)
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO sales_opportunities(id,customer_id,title,stage,priority,created_at,updated_at)
               VALUES('OPP-ACTIVE','CUS-G','Commercial progress','quote_sample','high',?,?)""",
            (now,now))
        self.assertEqual(G.preview_internal_tasks(self.conn)['items'],[])
        self.assertEqual(G.reconcile_internal_tasks(self.conn,limit=2)['created_count'],0)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM tasks').fetchone()[0],0)

    def test_customer_not_found_is_safe(self):
        self.assertEqual(G.project_customer(self.conn,'missing')['error'],'customer_not_found')


if __name__ == '__main__':
    unittest.main()
