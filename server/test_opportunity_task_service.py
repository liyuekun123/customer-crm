import os
import tempfile
import unittest
import datetime

import db
import opportunity_service as OPS
import opportunity_task_service as OTS
import opportunity_execution_service as OES
import task_work_service as TWS


class OpportunityTaskServiceTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="opp-task-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,profile_md,country,created_at,updated_at)
               VALUES('CUS-OT','Opportunity Task Co','跟进中','verified polymer converter','India',?,?)""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,email,is_primary,is_do_not_send,verify_result)
               VALUES('CON-OT','CUS-OT','Buyer','Procurement','buyer@example.com',1,0,'通过')"""
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,country,website,domain,company_type,buyer_fit,
                 review_priority,review_tier,total_score,discovery_status,
                 crm_customer_id,created_at,updated_at
               ) VALUES(
                 'PRO-OT','Opportunity Task Co','India','https://example.com','example.com',
                 'end_user','confirmed',90,'high',88,'promoted_to_crm','CUS-OT',?,?
               )""",
            (now, now),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _opp(self, stage, suffix):
        return OPS.create_opportunity(
            self.conn, 'CUS-OT', source_candidate_id='PRO-OT',
            title=f'{stage}-{suffix}', stage=stage, priority='normal', actor='test'
        )

    def test_company_research_retries_are_bounded_when_profile_stays_missing(self):
        now=db.now_str()
        self.conn.execute("UPDATE customers SET profile_md=NULL WHERE id='CUS-OT'")
        opp=self._opp('researching','bounded-research')

        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,opportunity_id,task_type,action,status,
                 processing_state,created_at,updated_at,done_at,is_send,note
               ) VALUES('TSK-RESEARCH-1','CUS-OT',?,'opportunity_research_company',
                        '补齐公司与应用背调','done','done',?,?,?,0,'attempt 1')""",
            (opp['id'],now,now,now),
        )
        one=OPS.next_best_action(self.conn,opp['id'])
        self.assertEqual(one['action'],'research_company')
        self.assertFalse(one['blocked'])

        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,opportunity_id,task_type,action,status,
                 processing_state,created_at,updated_at,done_at,is_send,note
               ) VALUES('TSK-RESEARCH-2','CUS-OT',?,'opportunity_research_company',
                        '补齐公司与应用背调','done','done',?,?,?,0,'attempt 2')""",
            (opp['id'],now,now,now),
        )
        blocked=OPS.next_best_action(self.conn,opp['id'])
        self.assertEqual(blocked['action'],'resolve_blocker')
        self.assertTrue(blocked['blocked'])
        self.assertEqual(blocked['retry_count'],2)
        self.assertEqual(blocked['retry_limit'],2)
        self.assertIn('停止自动重复背调',blocked['reason'])

        materialized=OTS.materialize_opportunity(self.conn,opp['id'],actor='test')
        self.assertEqual(materialized['status'],'blocked')
        self.assertFalse(materialized['created'])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM tasks WHERE opportunity_id=?",(opp['id'],)).fetchone()[0],
            2,
        )

    def test_stage_change_clears_stale_next_action_and_due_date(self):
        opp=OPS.create_opportunity(
            self.conn,'CUS-OT',title='stage transition',stage='quote_sample',
            next_action='补齐公司与应用背调',
            next_action_at='2026-10-01 10:00:00',
            actor='test',
        )
        changed=OPS.update_opportunity(
            self.conn,opp['id'],{'stage':'trial'},actor='test',
        )
        self.assertIsNone(changed['next_action'])
        self.assertIsNone(changed['next_action_at'])

        replaced=OPS.update_opportunity(
            self.conn,opp['id'],{
                'stage':'negotiating',
                'next_action':'确认商务条款',
                'next_action_at':'2026-10-27 10:00:00',
            },actor='test',
        )
        self.assertEqual(replaced['next_action'],'确认商务条款')
        self.assertEqual(replaced['next_action_at'],'2026-10-27 10:00:00')

    def test_contact_research_retries_are_bounded_when_no_sendable_contact(self):
        now=db.now_str()
        self.conn.execute("UPDATE customers SET profile_md='verified company profile' WHERE id='CUS-OT'")
        self.conn.execute("UPDATE contacts SET is_do_not_send=1 WHERE customer_id='CUS-OT'")
        opp=self._opp('ready_to_contact','bounded-contact')

        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,opportunity_id,task_type,action,status,
                 processing_state,created_at,updated_at,done_at,is_send,note
               ) VALUES('TSK-CONTACT-1','CUS-OT',?,'contact_research',
                        '补齐可用联系人','done','done',?,?,?,0,'attempt 1')""",
            (opp['id'],now,now,now),
        )
        one=OPS.next_best_action(self.conn,opp['id'])
        self.assertEqual(one['action'],'research_contact')
        self.assertFalse(one['blocked'])

        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,opportunity_id,task_type,action,status,
                 processing_state,created_at,updated_at,done_at,is_send,note
               ) VALUES('TSK-CONTACT-2','CUS-OT',?,'contact_research',
                        '补齐可用联系人','done','done',?,?,?,0,'attempt 2')""",
            (opp['id'],now,now,now),
        )
        blocked=OPS.next_best_action(self.conn,opp['id'])
        self.assertEqual(blocked['action'],'resolve_blocker')
        self.assertTrue(blocked['blocked'])
        self.assertEqual(blocked['retry_count'],2)
        self.assertEqual(blocked['retry_limit'],2)
        self.assertIn('停止自动重复研究',blocked['reason'])

        materialized=OTS.materialize_opportunity(self.conn,opp['id'],actor='test')
        self.assertEqual(materialized['status'],'blocked')
        self.assertFalse(materialized['created'])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM tasks WHERE opportunity_id=?",(opp['id'],)).fetchone()[0],
            2,
        )

    def test_all_active_stages_materialize_one_typed_task_without_outbox(self):
        expected = {
            'new': 'opportunity_qualify',
            'researching': 'opportunity_qualify',
            'ready_to_contact': 'first_touch',
            'contacted': 'opportunity_wait_reply',
            'engaged': 'opportunity_clarify_need',
            'qualified': 'opportunity_prepare_quote_sample',
            'quote_sample': 'opportunity_explicit_action',
            'trial': 'opportunity_explicit_action',
            'negotiating': 'opportunity_resolve_terms',
            'nurture': 'opportunity_nurture_review',
        }
        for idx, (stage, task_type) in enumerate(expected.items()):
            with self.subTest(stage=stage):
                opp = self._opp(stage, idx)
                out = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
                self.assertTrue(out['created'])
                task = dict(self.conn.execute(
                    "SELECT * FROM tasks WHERE id=?", (out['task_id'],)
                ).fetchone())
                self.assertEqual(task['task_type'], task_type)
                self.assertEqual(task['opportunity_id'], opp['id'])
                self.assertIn('【V3 Opportunity Task v1】', task['note'])
                self.assertEqual(task['status'], 'open')
                self.assertEqual(task['processing_state'], 'idle')
                if stage in {'ready_to_contact','engaged','negotiating'}:
                    self.assertEqual(task['is_send'], 1)
                    self.assertEqual(task['requires_approval'], 1)
                else:
                    self.assertEqual(task['is_send'], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)

    def test_materialization_is_idempotent_then_replaces_task_when_stage_changes(self):
        opp = self._opp('engaged', 'change')
        first = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        again = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        self.assertEqual(again['status'], 'reused')
        self.assertEqual(again['task_id'], first['task_id'])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND status='open'", (opp['id'],)
        ).fetchone()[0], 1)

        OPS.update_opportunity(self.conn, opp['id'], {'stage':'qualified'}, actor='test')
        changed = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        self.assertTrue(changed['created'])
        self.assertNotEqual(changed['task_id'], first['task_id'])
        old = self.conn.execute("SELECT status FROM tasks WHERE id=?", (first['task_id'],)).fetchone()
        new = self.conn.execute("SELECT task_type,status FROM tasks WHERE id=?", (changed['task_id'],)).fetchone()
        self.assertEqual(old['status'], 'cancelled')
        self.assertEqual(new['task_type'], 'opportunity_prepare_quote_sample')
        self.assertEqual(new['status'], 'open')

    def test_cancelled_materializer_task_resumes_once_without_fake_creates(self):
        """The Chemvera failure: exact idempotent match was already cancelled."""
        opp=OPS.create_opportunity(self.conn,"CUS-OT",
            source_candidate_id="PRO-OT",title="Synthetic valid quote",
            stage="quote_sample",next_action="核实已发报价有效期",
            next_action_at="2026-10-28 10:00:00",actor="test")
        first=OTS.materialize_opportunity(self.conn,opp["id"],actor="opportunity_task_worker")
        self.assertTrue(first["created"])
        tid=first["task_id"]
        previous=dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id=?",(tid,)).fetchone())
        OTS._cancel_materialized(self.conn,previous,
            reason=f"{OTS.VERSION}：原物化任务由系统取消，后续仍需核实",
            actor="opportunity_task_worker")
        self.conn.commit()
        assert self.conn.execute("SELECT status FROM tasks WHERE id=?",(tid,)).fetchone()[0]=="cancelled"
        before=self.conn.execute(
            "SELECT COUNT(*) FROM change_log WHERE entity='tasks' AND entity_id=?",(tid,)).fetchone()[0]
        recovered=OTS.materialize_opportunity(self.conn,opp["id"],actor="opportunity_task_worker")
        self.assertEqual(recovered["status"],"resumed")
        self.assertFalse(recovered["created"])
        self.assertEqual(recovered["task_id"],tid)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id=?",(tid,)).fetchone()[0],"open")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM change_log WHERE entity='tasks' AND entity_id=?",(tid,)).fetchone()[0],before+1)
        for _ in range(5):
            again=OTS.materialize_opportunity(self.conn,opp["id"],actor="opportunity_task_worker")
            self.assertEqual(again["status"],"reused")
            self.assertFalse(again["created"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM change_log WHERE entity='tasks' AND entity_id=?",(tid,)).fetchone()[0],before+1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=?",(opp["id"],)).fetchone()[0],1)

    def test_user_cancelled_exact_task_does_not_resurrect_or_forge_audit(self):
        opp=self._opp("qualified","Synthetic human cancellation")
        created=OTS.materialize_opportunity(self.conn,opp["id"],actor="opportunity_task_worker")
        tid=created["task_id"]
        self.conn.execute(
            "UPDATE tasks SET status='cancelled',done_at=? WHERE id=?",
            (db.now_str(),tid))
        import services as SV
        SV.log_change(self.conn,"tasks",tid,"status","open","cancelled",
                      actor="web",reason="人工取消，不再处理此商机任务")
        self.conn.commit()
        prior=self.conn.execute(
            "SELECT COUNT(*) FROM change_log WHERE entity='tasks' AND entity_id=?",(tid,)).fetchone()[0]
        for _ in range(4):
            result=OTS.materialize_opportunity(
                self.conn,opp["id"],actor="opportunity_task_worker")
            self.assertEqual(result["status"],"historical_task_closed")
            self.assertFalse(result["created"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM change_log WHERE entity='tasks' AND entity_id=?",(tid,)).fetchone()[0],prior)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id=?",(tid,)).fetchone()[0],"cancelled")

    def test_system_cancelled_task_resumes_when_only_evidence_key_changes(self):
        """Actual Chemvera: new quote evidence invalidated old note, not action."""
        from unittest.mock import patch
        opp=OPS.create_opportunity(self.conn,"CUS-OT",
            source_candidate_id="PRO-OT",title="Quote evidence change",
            stage="quote_sample",next_action="确认报价有效期",
            next_action_at="2026-10-28 10:00:00",actor="test")
        first=OTS.materialize_opportunity(
            self.conn,opp["id"],actor="opportunity_task_worker")
        tid=first["task_id"]
        old=dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id=?",(tid,)).fetchone())
        OTS._cancel_materialized(self.conn,old,reason=(
            f"{OTS.VERSION}：商机状态/事实变化导致证据键变更"),
            actor="opportunity_task_worker")
        self.conn.commit()
        revised={**OPS.next_best_action(self.conn,opp["id"]),
                 "evidence_key":"new_quote_validity_evidence"}
        with patch.object(OTS.OPS,"next_best_action",return_value=revised):
            result=OTS.materialize_opportunity(
                self.conn,opp["id"],actor="opportunity_task_worker")
        self.assertEqual(result["status"],"resumed")
        self.assertFalse(result["created"])
        row=dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id=?",(tid,)).fetchone())
        self.assertEqual(row["status"],"open")
        self.assertEqual(OTS._materialized_evidence_key(row),
                         "new_quote_validity_evidence")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=?",(opp["id"],)).fetchone()[0],1)

    def test_closed_opportunity_retires_materialized_task(self):
        opp = self._opp('engaged', 'close')
        made = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        OPS.update_opportunity(self.conn, opp['id'], {'stage':'won'}, actor='test')
        out = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        self.assertEqual(out['status'], 'closed')
        row = self.conn.execute("SELECT status FROM tasks WHERE id=?", (made['task_id'],)).fetchone()
        self.assertEqual(row['status'], 'cancelled')

    def test_missing_source_candidate_does_not_create_first_touch_send_task(self):
        opp = OPS.create_opportunity(
            self.conn, 'CUS-OT', title='manual ready', stage='ready_to_contact', actor='test'
        )
        out = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        task = dict(self.conn.execute("SELECT * FROM tasks WHERE id=?", (out['task_id'],)).fetchone())
        self.assertEqual(task['task_type'], 'opportunity_qualify')
        self.assertEqual(task['is_send'], 0)
        self.assertIn('缺少 source_candidate_id', task['note'])

    def test_customer_facing_stage_task_is_supported_provider_draft_not_human_or_unsupported(self):
        opp = self._opp('negotiating', 'queue')
        out = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        task = dict(self.conn.execute("SELECT * FROM tasks WHERE id=?", (out['task_id'],)).fetchone())
        cls = TWS.classify_task(task)
        self.assertEqual(cls['inferred_task_type'], 'opportunity_stage')
        snap = TWS.queue_snapshot(conn=self.conn)
        item = next(x for x in snap['items'] if x['id'] == out['task_id'])
        self.assertNotIn(item['queue'], {'needs_human','unsupported'})
        plan = TWS.plan_task_action(TWS.load_task_context(self.conn, task['id']), cls, TWS.evaluate_task_facts(TWS.load_task_context(self.conn, task['id']), cls))
        self.assertEqual(plan['action'], 'would_prepare_opportunity_followup_draft')
        self.assertTrue(plan['requires_provider'])
        self.assertFalse(plan['requires_human'])

    def test_existing_non_materializer_task_prevents_competing_task(self):
        opp = self._opp('qualified', 'existing')
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,opportunity_id,action,due_date,kind,priority,status,created_at,updated_at,is_send)
               VALUES('TSK-EXT','CUS-OT',?,'existing quote work',?,'action','A','open',?,?,0)""",
            (opp['id'], now, now, now),
        )
        self.conn.commit()
        out = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        self.assertEqual(out['status'], 'existing_task')
        self.assertEqual(out['task_id'], 'TSK-EXT')

    def _inquiry_identity_dependency(self):
        """Purely synthetic RFQ with a real inquiry but unfinished legal proof."""
        self.conn.execute("""UPDATE customers
           SET source_primary='Email Inquiry',
               domain=NULL,
               profile_md='【新询盘自动初步背调 v1】只核验到邮件，不代表独立主体证据'
           WHERE id='CUS-OT'""")
        opp=OPS.create_opportunity(
            self.conn,'CUS-OT',title='Synthetic AO inquiry',
            stage='quote_sample',actor='test')
        self.conn.execute("""INSERT INTO events(
          id,customer_id,channel,direction,event_type,subject,occurred_at_bj,
          body,created_at) VALUES(
          'EVT-ID-CHECK','CUS-OT','Email','in','客户回复','Synthetic RFQ',
          '2026-10-20 15:00:00','Quote request','2026-10-20')""")
        future=(datetime.datetime.now()+datetime.timedelta(days=2)).strftime(
            "%Y-%m-%d %H:%M:%S")
        self.conn.execute("""INSERT INTO tasks(
          id,customer_id,task_type,status,processing_state,action,due_date,
          attempt_index,created_at,updated_at,is_send) VALUES(
          'TSK-SOURCE','CUS-OT','lanjing_existing_country_research','open',
          'research_retry','核实企业主体与目的地',?,2,
          '2026-10-21','2026-10-21',0)""",(future,))
        self.conn.commit()
        return opp,future

    def test_inbound_quote_not_blocked_by_separate_country_research(self):
        opp,future=self._inquiry_identity_dependency()
        rec=OPS.next_best_action(self.conn,opp['id'])
        self.assertFalse(rec['blocked'])
        self.assertEqual(rec['action'],'prepare_quote_sample')
        first=OTS.materialize_opportunity(
            self.conn,opp['id'],actor='opportunity_task_worker')
        self.assertTrue(first['created'])
        self.assertEqual(first['task_type'],'opportunity_prepare_quote_sample')
        row=dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id=?",(first['task_id'],)).fetchone())
        self.assertEqual(row['opportunity_id'],opp['id'])
        self.assertEqual(row['requires_approval'],0)
        self.assertEqual(row['is_send'],0)
        count=self.conn.execute(
            "SELECT COUNT(*) FROM change_log WHERE entity='tasks' AND entity_id=?",
            (row['id'],)).fetchone()[0]
        for _ in range(8):
            again=OTS.materialize_opportunity(
                self.conn,opp['id'],actor='opportunity_task_worker')
            self.assertEqual(again['status'],'reused')
            self.assertEqual(again['task_id'],row['id'])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM change_log WHERE entity='tasks' AND entity_id=?",
            (row['id'],)).fetchone()[0],count)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND status='open'",
            (opp['id'],)).fetchone()[0],1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE customer_id=? AND task_type='opportunity_commercial_identity_gate'",
            ('CUS-OT',)).fetchone()[0],0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_quote_preparation_is_independent_of_delayed_country_research(self):
        opp,future=self._inquiry_identity_dependency()
        first=OTS.materialize_opportunity(
            self.conn,opp['id'],actor='opportunity_task_worker')
        tid=first['task_id']
        self.assertEqual(first['task_type'],'opportunity_prepare_quote_sample')
        task=self.conn.execute(
            "SELECT * FROM tasks WHERE id=?",(tid,)).fetchone()
        self.assertEqual(task['status'],'open')
        self.assertIsNone(task['claimed_by'])
        self.assertEqual(self.conn.execute(
            "SELECT due_date FROM tasks WHERE id='TSK-SOURCE'").fetchone()[0],future)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        again=OTS.materialize_opportunity(
            self.conn,opp['id'],actor='opportunity_task_worker')
        self.assertEqual(again['status'],'reused')
        self.assertEqual(again['task_id'],tid)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND task_type='opportunity_commercial_identity_gate'",
            (opp['id'],)).fetchone()[0],0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_historical_customer_rfq_generates_quote_preparation_not_identity_gate(self):
        """Real inbound can prepare quote work without causing an unapproved send."""
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,profile_md,country,created_at,updated_at)
               VALUES('CUS-TEC','Sample Historical Buyer','跟进中',NULL,'Testland',?,?)""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,
                        occurred_at_bj,subject,body,created_at)
               VALUES('EVT-TEC','CUS-TEC','Email','in','客户回复',
                      '2026-10-21 15:00:00','Re: RFQ','Please quote us',?)""",
            (now,),
        )
        opp = OPS.create_opportunity(
            self.conn, 'CUS-TEC', title='AO-168 quotation',
            stage='quote_sample', priority='normal', actor='test'
        )
        first = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
        self.assertTrue(first['created'])
        task = dict(self.conn.execute(
            'SELECT * FROM tasks WHERE id=?', (first['task_id'],)
        ).fetchone())
        self.assertEqual(task['task_type'], 'opportunity_prepare_quote_sample')
        self.assertEqual(task['is_send'], 0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        for _ in range(6):
            result = OTS.materialize_opportunity(self.conn, opp['id'], actor='test')
            self.assertEqual(result['status'], 'reused')
            self.assertEqual(result['task_id'], task['id'])
        self.assertEqual(self.conn.execute(
            'SELECT COUNT(*) FROM tasks WHERE opportunity_id=?', (opp['id'],)
        ).fetchone()[0], 1)
        self.assertEqual(self.conn.execute(
            'SELECT COUNT(*) FROM email_outbox'
        ).fetchone()[0], 0)



if __name__ == '__main__':
    unittest.main()
