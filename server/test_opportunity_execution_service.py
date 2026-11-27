import os
import datetime
import tempfile
import unittest

import agent_work_service as AWS
import db
from db import IdGen
from importers import common as C
import email_ai_provider as AIP
import email_outbox_service as EOS
import email_result_service as ERS
import opportunity_draft_service as ODS
import opportunity_execution_service as OES
import opportunity_service as OPS
import opportunity_task_service as OTS
import task_work_service as TWS


class OpportunityExecutionServiceTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="opp-exec-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,profile_md,country,created_at,updated_at)
               VALUES('CUS-OE','Opportunity Exec Co','跟进中','verified profile','India',?,?)""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,email,is_primary,is_do_not_send,verify_result,role_class
               ) VALUES(
                 'CON-OE','CUS-OE','Buyer','Procurement','buyer@example.com',1,0,'通过','采购'
               )"""
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,country,website,domain,company_type,buyer_fit,
                 buyer_fit_reason,review_priority,review_tier,total_score,discovery_status,
                 crm_customer_id,created_at,updated_at
               ) VALUES(
                 'PRO-OE','Opportunity Exec Co','India','https://example.com','example.com',
                 'end_user','confirmed','polymer converter with additive purchasing evidence',
                 90,'high',88,'promoted_to_crm','CUS-OE',?,?
               )""",
            (now, now),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _opp(self, stage, title="test project"):
        return OPS.create_opportunity(
            self.conn, 'CUS-OE', source_candidate_id='PRO-OE',
            title=title, stage=stage, actor='test'
        )

    def test_inbound_preliminary_research_finishes_without_identity_manual_gate(self):
        self.conn.execute(
            """UPDATE customers SET source_primary='Email Inquiry',domain=NULL,
               profile_md='【新询盘自动初步背调 v1】证据仅为客户主动询价'
               WHERE id='CUS-OE'""")
        opp=self._opp("quote_sample","Buyer requests AO-168 price")
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,opportunity_id,task_type,
                 kind,status,processing_state,worker_state,claimed_by,
                 action,due_date,created_at,updated_at,is_send)
               VALUES('TSK-INQ-RESEARCH','CUS-OE',?,'opportunity_research_company',
                 'action','open','claimed','running','opp-test-worker',
                 'Research buyer',?,?,?,0)""",(opp["id"],now,now,now))
        self.conn.commit()
        task=dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-INQ-RESEARCH'").fetchone())
        result=OES.execute_research_company(
            self.conn,task,worker_id="opp-test-worker")
        self.assertTrue(result["executed"])
        self.assertFalse(result["company_identity_verified"])
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id='TSK-INQ-RESEARCH'"
        ).fetchone()[0],"done")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND task_type='opportunity_commercial_identity_gate'",
            (opp["id"],)).fetchone()[0],0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def _claim(self, task_id, worker_id="opp-test-worker"):
        self.conn.execute(
            """UPDATE tasks SET claimed_by=?,processing_state='claimed',worker_state='running',
               claimed_at=?,lease_until=? WHERE id=? AND status='open'""",
            (worker_id, db.now_str(), '2099-01-01 00:00:00', task_id),
        )
        self.conn.commit()

    def _insert_scheduled_email(self, task_id, email_id="EML-OE"):
        now = db.now_str()
        row = {
            'to_addr':'buyer@example.com','cc':'','subject':'Project follow-up',
            'body_text':'Hello from China','body_html':'','attachments_json':'[]',
            'send_at_beijing':'2026-10-03 10:00','reply_to_inbound_id':'',
            'in_reply_to':'','references_json':'[]',
        }
        content_hash = EOS.compute_content_hash(row)
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,contact_id,task_id,to_addr,cc,subject,body_text,body_html,
                 attachments_json,send_at_beijing,status,approval_status,content_hash,
                 approved_content_hash,email_mcp_msgid,scheduled_at,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                email_id,'CUS-OE','CON-OE',task_id,row['to_addr'],row['cc'],row['subject'],
                row['body_text'],row['body_html'],row['attachments_json'],row['send_at_beijing'],
                'scheduled','approved',content_hash,content_hash,f'job-{email_id}',now,now,now,
            ),
        )
        self.conn.commit()
        return content_hash

    def _apply_email_sent(self, email_id, content_hash, sent_at='2026-10-03 16:00:00'):
        result = ERS.apply_email_result(
            self.conn, email_id,
            {
                'external_id':email_id,'msgid':f'job-{email_id}','request_hash':content_hash,
                'status':'sent','smtp_status':'sent','archive_status':'archived',
                'smtp_message_id':f'<{email_id}@example.test>','sent_at':sent_at,
            },
        )
        self.conn.commit()
        return result

    def _run_worker(self, mode, limit=1):
        old_conn = TWS.get_conn
        TWS.get_conn = lambda: db.get_conn(self.path)
        try:
            return TWS.process_batch(limit, mode=mode)
        finally:
            TWS.get_conn = old_conn

    def _make_due(self, task_id):
        due = (datetime.datetime.now() - datetime.timedelta(minutes=1)).strftime('%Y-%m-%d %H:%M:%S')
        self.conn.execute(
            """UPDATE tasks SET due_date=?,trigger_at=?,next_worker_at=?
               WHERE id=? AND status='open'""",
            (due, due, due, task_id),
        )
        self.conn.commit()

    def _make_whatsapp_only_registered(self):
        now = db.now_str()
        self.conn.execute(
            """UPDATE contacts SET email=NULL,whatsapp='+919876543210',
               notes='Prospect PRO-OE / contact PC-OE' WHERE id='CON-OE'"""
        )
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,name,role_type,whatsapp,wa_lookup_status,wa_checked_at,
                 wa_lookup_source,verification_status,created_at,updated_at
               ) VALUES(
                 'PC-OE','PRO-OE','Buyer','buyer','+919876543210','registered',?,
                 'test','verified',?,?
               )""", (now, now, now),
        )
        self.conn.commit()

    def test_research_then_qualify_reaches_ready_to_contact_without_outbox(self):
        now = db.now_str()
        self.conn.execute("UPDATE customers SET profile_md='' WHERE id='CUS-OE'")
        self.conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,evidence_type,source_url,raw_text,confidence,created_at
               ) VALUES(
                 'EVI-OE','PRO-OE','official_website','https://example.com/about',
                 'We manufacture polymer compounds and purchase additive raw materials.',0.95,?
               )""", (now,),
        )
        opp = self._opp('new')
        first = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        self._claim(first['task_id'])
        researched = OES.execute(self.conn, first['task_id'], worker_id='opp-test-worker')
        self.conn.commit()
        self.assertEqual(researched['action'], 'opportunity_company_researched')
        qualify = self.conn.execute(
            """SELECT * FROM tasks WHERE opportunity_id=? AND status='open'
               AND task_type='opportunity_qualify'""", (opp['id'],)
        ).fetchone()
        self.assertIsNotNone(qualify)
        self._claim(qualify['id'])
        qualified = OES.execute(self.conn, qualify['id'], worker_id='opp-test-worker')
        self.conn.commit()
        self.assertTrue(qualified['executed'])
        self.assertEqual(OPS.get_opportunity(self.conn, opp['id'])['stage'], 'ready_to_contact')
        self.assertIsNotNone(self.conn.execute(
            """SELECT id FROM tasks WHERE opportunity_id=? AND status='open'
               AND task_type='first_touch'""", (opp['id'],)
        ).fetchone())
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)

    def test_real_first_touch_send_advances_to_contacted_and_creates_one_wait_idempotently(self):
        opp = self._opp('ready_to_contact')
        mat = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        content_hash = self._insert_scheduled_email(mat['task_id'], 'EML-FIRST')
        result = self._apply_email_sent('EML-FIRST', content_hash)
        signal = result['opportunity_signal']
        self.assertTrue(signal['applied'])
        self.assertEqual(signal['stage_before'], 'ready_to_contact')
        self.assertEqual(signal['stage_after'], 'contacted')
        self.assertEqual(OPS.get_opportunity(self.conn, opp['id'])['stage'], 'contacted')
        wait = self.conn.execute(
            """SELECT * FROM tasks WHERE opportunity_id=?
               AND trigger_type='opportunity_sent_wait'""", (opp['id'],)
        ).fetchone()
        self.assertIsNotNone(wait)
        self.assertEqual(wait['task_type'], 'opportunity_wait_reply')
        self.assertEqual(wait['source_task_id'], mat['task_id'])
        self.assertEqual(wait['source_event_id'], result['event_id'])
        self.assertEqual(wait['is_send'], 0)
        repeated = self._apply_email_sent('EML-FIRST', content_hash)
        self.assertTrue(repeated['opportunity_signal']['reused'])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND trigger_type='opportunity_sent_wait'",
            (opp['id'],),
        ).fetchone()[0], 1)

    def test_taskless_quote_reply_send_advances_qualified_and_creates_one_wait(self):
        opp = self._opp('qualified', 'quote request')
        inbound_event_id = C.add_event(
            self.conn, IdGen(self.conn, 'events', 'EVT'), 'CUS-OE',
            channel='email', direction='in', event_type='客户回复',
            occurred_at_bj='2026-10-03 13:00:00',
            subject='Re: quote', body='Please send current prices.',
            source='test', contact_id='CON-OE',
        )
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO email_inbound(
                 id,imap_folder,imap_uidvalidity,imap_uid,message_id_norm,
                 references_json,from_addr,to_json,cc_json,subject,body_text,
                 attachments_json,received_at_bj,kind,match_status,
                 customer_id,contact_id,event_id,created_at,updated_at
               ) VALUES(
                 'INB-Q-1','INBOX','1','9001','<quote-reply@example.test>',
                 '[]','buyer@example.com','[]','[]','Re: quote',
                 'Please send current prices.','[]','2026-10-03 13:00:00',
                 'reply','applied','CUS-OE','CON-OE',?,?,?
               )""",
            (inbound_event_id, now, now),
        )
        review_id = C.add_structured_task(
            self.conn, IdGen(self.conn, 'tasks', 'TSK'), 'CUS-OE',
            opportunity_id=opp['id'],
            action='处理客户报价请求', due_date=now,
            event_id=inbound_event_id, kind='action', priority='A',
            note='reply review', is_send=0, task_type='reply_review',
            trigger_type='customer_reply', trigger_at=now,
            requires_approval=False, policy={'requires_approval': False},
            source_event_id=inbound_event_id,
        )
        self.conn.execute(
            """INSERT INTO email_reply_analysis(
                 id,inbound_id,customer_id,event_id,provider,prompt_version,input_hash,
                 status,summary,suggested_intent,requested_products_json,
                 unsupported_products_json,requested_actions_json,questions_json,
                 risk_flags_json,confidence,created_at,updated_at,analyzed_at
               ) VALUES(
                 'AIR-Q-1','INB-Q-1','CUS-OE',?,'test','v1','hash-q-1',
                 'analyzed','Customer requests quote','询价','["AO-1010"]',
                 '[]','["quote"]','[]','[]',0.95,?,?,?
               )""",
            (inbound_event_id, now, now, now),
        )
        self.conn.execute(
            "UPDATE tasks SET status='done',processing_state='done',done_at=? WHERE id=?",
            (now, review_id),
        )
        row = {
            'to_addr':'buyer@example.com','cc':'','subject':'Re: quote',
            'body_text':'AO-1010: USD 2.95/kg FOB Qingdao','body_html':'',
            'attachments_json':'[]','send_at_beijing':'2026-10-03 15:00',
            'reply_to_inbound_id':'INB-Q-1','in_reply_to':'<quote-reply@example.test>',
            'references_json':'["<quote-reply@example.test>"]',
        }
        content_hash = EOS.compute_content_hash(row)
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,contact_id,task_id,reply_to_inbound_id,to_addr,cc,
                 subject,body_text,body_html,attachments_json,send_at_beijing,
                 status,approval_status,content_hash,approved_content_hash,
                 email_mcp_msgid,scheduled_at,created_at,updated_at
               ) VALUES(
                 'EML-Q-1','CUS-OE','CON-OE',NULL,'INB-Q-1',?,?,?,?,?,?,
                 '2026-10-03 15:00','scheduled','approved',?,?,
                 'job-EML-Q-1',?,?,?
               )""",
            (
                row['to_addr'], row['cc'], row['subject'], row['body_text'],
                row['body_html'], row['attachments_json'], content_hash, content_hash,
                now, now, now,
            ),
        )
        self.conn.commit()

        result = self._apply_email_sent(
            'EML-Q-1', content_hash, '2026-10-03 15:35:00'
        )
        signal = result['opportunity_signal']
        self.assertTrue(signal['applied'])
        self.assertEqual(signal['source_task_type'], 'reply_quote')
        self.assertEqual(signal['stage_before'], 'qualified')
        self.assertEqual(signal['stage_after'], 'quote_sample')
        self.assertEqual(OPS.get_opportunity(self.conn, opp['id'])['stage'], 'quote_sample')
        wait = self.conn.execute(
            """SELECT * FROM tasks
               WHERE opportunity_id=? AND trigger_type='opportunity_sent_wait'""",
            (opp['id'],),
        ).fetchone()
        self.assertIsNotNone(wait)
        self.assertIsNone(wait['source_task_id'])
        self.assertEqual(wait['source_event_id'], result['event_id'])
        self.assertGreater(wait['due_date'], '2026-10-03 15:35:00')
        reconcile = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        self.assertEqual(reconcile['status'], 'existing_task')

        repeated = self._apply_email_sent(
            'EML-Q-1', content_hash, '2026-10-03 15:35:00'
        )
        self.assertTrue(repeated['opportunity_signal']['reused'])
        self.assertEqual(
            self.conn.execute(
                """SELECT COUNT(*) FROM tasks
                   WHERE opportunity_id=? AND trigger_type='opportunity_sent_wait'""",
                (opp['id'],),
            ).fetchone()[0],
            1,
        )

    def test_stage_followup_send_keeps_stage_and_wait_blocks_duplicate_materialization(self):
        opp = self._opp('engaged')
        mat = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        self.assertEqual(mat['task_type'], 'opportunity_clarify_need')
        content_hash = self._insert_scheduled_email(mat['task_id'], 'EML-STAGE')
        result = self._apply_email_sent('EML-STAGE', content_hash)
        self.assertTrue(result['opportunity_signal']['applied'])
        self.assertEqual(OPS.get_opportunity(self.conn, opp['id'])['stage'], 'engaged')
        reconcile = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        self.assertEqual(reconcile['status'], 'existing_task')
        wait = self.conn.execute(
            """SELECT * FROM tasks WHERE opportunity_id=? AND status='open'
               AND task_type='opportunity_wait_reply'""", (opp['id'],)
        ).fetchone()
        self.assertIsNotNone(wait)
        self.assertEqual(self.conn.execute(
            """SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND status='open'
               AND task_type='opportunity_clarify_need'""", (opp['id'],)
        ).fetchone()[0], 0)

    def test_wait_reply_routes_real_reply_to_opportunity_reply_review_without_duplicate_draft(self):
        opp = self._opp('ready_to_contact')
        mat = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        content_hash = self._insert_scheduled_email(mat['task_id'], 'EML-REPLY')
        sent = self._apply_email_sent('EML-REPLY', content_hash, '2098-01-01 10:00:00')
        wait_id = sent['opportunity_signal']['wait_task_id']
        reply_id = C.add_event(
            self.conn, IdGen(self.conn, 'events', 'EVT'), 'CUS-OE',
            channel='email', direction='in', event_type='客户回复',
            occurred_at_bj='2098-01-01 11:00:00', subject='Re: project',
            body='Please send your quotation and technical data for our polypropylene project.',
            source='test', contact_id='CON-OE',
        )
        self.conn.commit()
        self._claim(wait_id)
        out = OES.execute(self.conn, wait_id, worker_id='opp-test-worker')
        self.conn.commit()
        self.assertTrue(out['executed'])
        self.assertEqual(out['reply_event_id'], reply_id)
        self.assertEqual(OPS.get_opportunity(self.conn, opp['id'])['stage'], 'engaged')
        # Policy V2 may route a literal commercial request to a more specific
        # internal typed review, rather than the old generic reply_review.
        review = self.conn.execute(
            """SELECT * FROM tasks WHERE opportunity_id=? AND status='open'
               AND task_type IN ('reply_review','reply_prepare_quote','reply_prepare_material')""",
            (opp['id'],)
        ).fetchone()
        self.assertIsNotNone(review)
        self.assertEqual(review['event_id'], reply_id)
        self.assertEqual(self.conn.execute(
            """SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND status='open'
               AND task_type='opportunity_clarify_need'""", (opp['id'],)
        ).fetchone()[0], 0)

    def test_wait_reply_without_real_sent_evidence_reschedules_and_creates_no_outbox(self):
        opp = self._opp('contacted')
        mat = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        self.assertEqual(mat['task_type'], 'opportunity_wait_reply')
        self._claim(mat['task_id'])
        out = OES.execute(self.conn, mat['task_id'], worker_id='opp-test-worker')
        self.conn.commit()
        self.assertEqual(out['action'], 'opportunity_rescheduled')
        task = self.conn.execute("SELECT * FROM tasks WHERE id=?", (mat['task_id'],)).fetchone()
        self.assertEqual(task['status'], 'open')
        self.assertEqual(task['processing_state'], 'idle')
        self.assertIn('【Opportunity发送证据自动复核】', task['note'])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)

    def test_wait_reply_max_attempts_still_routes_to_opportunity_executor(self):
        opp = self._opp('ready_to_contact')
        mat = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        content_hash = self._insert_scheduled_email(mat['task_id'], 'EML-WAIT-PLAN')
        sent = self._apply_email_sent('EML-WAIT-PLAN', content_hash, '2026-10-03 10:00:00')
        wait_id = sent['opportunity_signal']['wait_task_id']
        context = TWS.load_task_context(self.conn, wait_id)
        classification = TWS.classify_task(context['task'])
        facts = TWS.evaluate_task_facts(context, classification)
        plan = TWS.plan_task_action(context, classification, facts)
        self.assertTrue(facts['max_attempts_reached'])
        self.assertEqual(classification['inferred_task_type'], 'opportunity_stage')
        self.assertEqual(plan['action'], 'would_execute_opportunity_stage_workflow')

    def test_taskless_reply_wait_uses_source_ref_sent_evidence(self):
        opp = self._opp('quote_sample')
        source_task = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        self._insert_scheduled_email(source_task['task_id'], 'EML-TASKLESS')
        self.conn.execute(
            """UPDATE email_outbox SET task_id=NULL,status='sent',approval_status='approved',
               sent_at='2026-10-03 15:35:02',updated_at=? WHERE id='EML-TASKLESS'""",
            (db.now_str(),),
        )
        C.add_event(
            self.conn, IdGen(self.conn, 'events', 'EVT'), 'CUS-OE',
            channel='email', direction='in', event_type='客户回复',
            occurred_at_bj='2026-10-03 13:27:00', subject='Re: quote request',
            body='Please share your current prices for reference.', source='test',
            contact_id='CON-OE',
        )
        note = "\n".join([
            '【V3 Opportunity Sent Wait v1】',
            f'opportunity_id={opp["id"]}',
            'source_task_id=',
            'source_task_type=reply_quote',
            'source_ref_id=EML-TASKLESS',
            'source_channel=email',
            'sent_at=2026-10-03 15:35:02',
        ])
        wait_id = C.add_structured_task(
            self.conn, IdGen(self.conn, 'tasks', 'TSK'), 'CUS-OE',
            opportunity_id=opp['id'], action='等待商机客户回复',
            due_date='2026-10-06 10:00:00', kind='waiting', priority='A',
            note=note, is_send=0, task_type='opportunity_wait_reply',
            trigger_type='opportunity_sent_wait', trigger_at='2026-10-06 10:00:00',
            max_attempts=1, requires_approval=False,
            policy={
                'on_reply':'analyze_reply','on_no_reply':'prepare_followup',
                'after_max_attempts':'low_frequency','channel':'email',
                'allow_channel_switch':False,'requires_approval':False,
            },
            next_worker_at='2026-10-06 10:00:00',
        )
        self.conn.commit()
        self._claim(wait_id)
        out = OES.execute(self.conn, wait_id, worker_id='opp-test-worker')
        self.conn.commit()
        self.assertTrue(out['executed'])
        self.assertEqual(out['action'], 'opportunity_no_reply_followup_created')
        follow = self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (out['next_task_id'],)
        ).fetchone()
        self.assertIsNotNone(follow)
        self.assertEqual(follow['task_type'], 'opportunity_contact_followup')
        self.assertEqual(follow['status'], 'open')
        follow_context = TWS.load_task_context(self.conn, follow['id'])
        follow_classification = TWS.classify_task(follow_context['task'])
        follow_facts = TWS.evaluate_task_facts(follow_context, follow_classification)
        follow_plan = TWS.plan_task_action(
            follow_context, follow_classification, follow_facts
        )
        self.assertFalse(follow_facts['reply_exists'])
        self.assertEqual(follow_plan['action'], 'would_prepare_opportunity_followup_draft')
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox WHERE task_id=?", (wait_id,)
        ).fetchone()[0], 0)

    def test_opportunity_email_draft_is_awaiting_approval_only(self):
        opp = self._opp('engaged')
        mat = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        old = AIP.generate_followup
        self._make_due(mat['task_id'])
        AIP.generate_followup = lambda ctx: {
            'summary':'澄清项目需求','suggested_next_step':'等待客户补充应用信息',
            'focus_products':[],'suggested_subject':'Project application details',
            'suggested_body':(
                'Dear Buyer,\n\nWe source polymer additives from China. '
                'Could you please share the polymer/application and the main requirement for this project?'
            ),
            'confidence':0.92,'risk_flags':[],
        }
        try:
            out = self._run_worker('draft')
        finally:
            AIP.generate_followup = old
        item = next(x for x in out['items'] if x['id'] == mat['task_id'])
        self.assertEqual(item['draft_mode']['action'], 'created_awaiting_approval_draft')
        row = self.conn.execute("SELECT * FROM email_outbox WHERE task_id=?", (mat['task_id'],)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row['status'], 'awaiting_approval')
        self.assertEqual(row['approval_status'], 'awaiting_approval')
        self.assertIsNone(row['approved_at'])
        self.assertIsNone(row['scheduled_at'])
        self.assertIsNone(row['sent_at'])

    def test_opportunity_whatsapp_draft_requires_registered_evidence_and_stays_awaiting_approval(self):
        self._make_whatsapp_only_registered()
        opp = self._opp('engaged')
        mat = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        old_status = AIP.provider_status
        self._make_due(mat['task_id'])
        old_gen = AIP.generate_opportunity_whatsapp
        old_timing = AWS._safe_send_time
        AIP.provider_status = lambda: {'configured':True,'mode':'fake','model':'test','effective_model':'test'}
        AIP.generate_opportunity_whatsapp = lambda ctx: {
            'summary':'澄清需求','suggested_next_step':'等待客户回复',
            'suggested_message':(
                'Hello, this is Alex Li from Qingdao Luoke Chemical in China. '
                'Could you share the polymer/application and the main requirement for this project?'
            ),
            'confidence':0.93,'risk_flags':[],
        }
        AWS._safe_send_time = lambda customer, channel: {'send_at_beijing':'2099-01-01 10:30','note':'test'}
        try:
            out = self._run_worker('draft')
        finally:
            AIP.provider_status = old_status
            AIP.generate_opportunity_whatsapp = old_gen
            AWS._safe_send_time = old_timing
        item = next(x for x in out['items'] if x['id'] == mat['task_id'])
        self.assertEqual(item['draft_mode']['action'], 'created_awaiting_approval_draft')
        row = self.conn.execute("SELECT * FROM whatsapp_outbox WHERE task_id=?", (mat['task_id'],)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row['status'], 'awaiting_approval')
        self.assertEqual(row['approval_status'], 'awaiting_approval')
        self.assertEqual(row['ai_prompt_version'], AIP.OPPORTUNITY_WHATSAPP_PROMPT_VERSION)
        self.assertIsNone(row['approved_at'])
        self.assertIsNone(row['scheduled_at'])
        self.assertIsNone(row['executed_at'])

    def test_whatsapp_approval_cap_blocks_before_provider(self):
        self._make_whatsapp_only_registered()
        opp = self._opp('engaged')
        mat = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        calls = {'provider': 0}
        old_check = ODS.ABS.check
        old_status = AIP.provider_status
        ODS.ABS.check = lambda conn, channel, **kwargs: {
            'allowed':False,'channel':channel,'cap':1,'active':1,
        }
        def provider_status():
            calls['provider'] += 1
            raise AssertionError('Provider must not be called when approval capacity is full')
        AIP.provider_status = provider_status
        try:
            result = ODS.generate_for_task(self.conn, mat['task_id'])
        finally:
            ODS.ABS.check = old_check
            AIP.provider_status = old_status
        self.assertEqual(result['status'], 'approval_cap_reached')
        self.assertEqual(calls['provider'], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)

    def test_opportunity_provider_failure_retries_30_minutes_without_fallback_draft(self):
        opp = self._opp('engaged')
        mat = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        old = AIP.generate_followup
        self._make_due(mat['task_id'])
        AIP.generate_followup = lambda ctx: (_ for _ in ()).throw(
            AIP.EmailAIError('temporary provider down')
        )
        try:
            out = self._run_worker('draft')
        finally:
            AIP.generate_followup = old
        item = next(x for x in out['items'] if x['id'] == mat['task_id'])
        self.assertEqual(item['draft_mode']['action'], 'provider_retry_scheduled')
        self.assertEqual(item['draft_mode']['retry_attempt'], 1)
        task = self.conn.execute("SELECT * FROM tasks WHERE id=?", (mat['task_id'],)).fetchone()
        self.assertEqual(task['status'], 'open')
        self.assertEqual(task['processing_state'], 'idle')
        self.assertIn('【商机Provider自动重试】第1次', task['note'])
        self.assertTrue(task['next_worker_at'])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)

    def test_linked_reply_review_quote_send_advances_and_waits_instead_of_redrafting(self):
        opp = self._opp('qualified', 'linked reply quote')
        inbound_event_id = C.add_event(
            self.conn, IdGen(self.conn, 'events', 'EVT'), 'CUS-OE',
            channel='email', direction='in', event_type='客户回复',
            occurred_at_bj='2026-10-03 13:00:00', subject='Re: quote',
            body='Please quote AO-1010 for our project.', source='test',
            contact_id='CON-OE',
        )
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO email_inbound(
                 id,imap_folder,imap_uidvalidity,imap_uid,message_id_norm,
                 references_json,from_addr,to_json,cc_json,subject,body_text,
                 attachments_json,received_at_bj,kind,match_status,
                 customer_id,contact_id,event_id,created_at,updated_at
               ) VALUES(
                 'INB-LINK-Q','INBOX','1','9101','<linked-quote@example.test>',
                 '[]','buyer@example.com','[]','[]','Re: quote',
                 'Please quote AO-1010 for our project.','[]','2026-10-03 13:00:00',
                 'reply','applied','CUS-OE','CON-OE',?,?,?
               )""",
            (inbound_event_id, now, now),
        )
        review_id = C.add_structured_task(
            self.conn, IdGen(self.conn, 'tasks', 'TSK'), 'CUS-OE',
            opportunity_id=opp['id'], action='处理客户报价请求', due_date=now,
            event_id=inbound_event_id, kind='action', priority='A', note='reply review',
            is_send=0, task_type='reply_review', trigger_type='customer_reply',
            trigger_at=now, requires_approval=True,
            policy={'channel':'email','requires_approval':True},
            source_event_id=inbound_event_id,
        )
        self.conn.execute(
            """INSERT INTO email_reply_analysis(
                 id,inbound_id,customer_id,event_id,provider,prompt_version,input_hash,
                 status,summary,suggested_intent,requested_products_json,
                 unsupported_products_json,requested_actions_json,questions_json,
                 risk_flags_json,confidence,created_at,updated_at,analyzed_at
               ) VALUES(
                 'AIR-LINK-Q','INB-LINK-Q','CUS-OE',?,'test','v1','hash-link-q',
                 'analyzed','Customer requests quote','询价','[\"AO-1010\"]',
                 '[]','[\"quote\"]','[]','[]',0.95,?,?,?
               )""",
            (inbound_event_id, now, now, now),
        )
        row = {
            'to_addr':'buyer@example.com','cc':'','subject':'Re: quote',
            'body_text':'AO-1010: USD 2.95/kg FOB Qingdao','body_html':'',
            'attachments_json':'[]','send_at_beijing':'2026-10-03 15:00',
            'reply_to_inbound_id':'INB-LINK-Q','in_reply_to':'<linked-quote@example.test>',
            'references_json':'[\"<linked-quote@example.test>\"]',
        }
        content_hash = EOS.compute_content_hash(row)
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,contact_id,task_id,reply_to_inbound_id,in_reply_to,references_json,
                 to_addr,cc,subject,body_text,body_html,attachments_json,send_at_beijing,
                 status,approval_status,content_hash,approved_content_hash,
                 email_mcp_msgid,scheduled_at,created_at,updated_at
               ) VALUES(
                 'EML-LINK-Q','CUS-OE','CON-OE',?,'INB-LINK-Q','<linked-quote@example.test>',
                 '[\"<linked-quote@example.test>\"]',?,?,?,?,?,?,?,'scheduled','approved',?,?,
                 'job-EML-LINK-Q',?,?,?
               )""",
            (
                review_id, row['to_addr'], row['cc'], row['subject'], row['body_text'],
                row['body_html'], row['attachments_json'], row['send_at_beijing'],
                content_hash, content_hash, now, now, now,
            ),
        )
        self.conn.commit()

        result = self._apply_email_sent(
            'EML-LINK-Q', content_hash, '2026-10-03 15:35:00'
        )
        signal = result['opportunity_signal']
        self.assertTrue(signal['applied'])
        self.assertEqual(signal['source_task_type'], 'reply_quote')
        self.assertEqual(signal['source_task_id'], review_id)
        self.assertEqual(signal['stage_before'], 'qualified')
        self.assertEqual(signal['stage_after'], 'quote_sample')
        self.assertEqual(OPS.get_opportunity(self.conn, opp['id'])['stage'], 'quote_sample')
        review = self.conn.execute("SELECT status FROM tasks WHERE id=?", (review_id,)).fetchone()
        self.assertEqual(review['status'], 'done')
        wait = self.conn.execute(
            """SELECT * FROM tasks WHERE opportunity_id=? AND status='open'
               AND task_type='opportunity_wait_reply'""", (opp['id'],)
        ).fetchone()
        self.assertIsNotNone(wait)
        self.assertEqual(wait['source_task_id'], review_id)
        reconcile = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        self.assertEqual(reconcile['status'], 'existing_task')
        self.assertEqual(self.conn.execute(
            """SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND status='open'
               AND task_type='opportunity_follow_quote_sample'""", (opp['id'],)
        ).fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
