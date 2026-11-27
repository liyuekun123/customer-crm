"""Isolated scheduler P0 incidents: never start real workers, AI or Web Push."""
import datetime as dt
import json
import os
import tempfile
import unittest
from unittest import mock

import db
import provider_efficiency_guard as GUARD
import scheduler_incident_watchdog as WATCH
import alert_policy as ALERT_POLICY


class SchedulerIncidentWatchdogTests(unittest.TestCase):
    NOW = dt.datetime(2026, 11, 22, 8, 0, 0)

    def setUp(self):
        f, self.path = tempfile.mkstemp(prefix="scheduler-incident-",suffix=".db")
        os.close(f)
        self.addCleanup(lambda: os.path.exists(self.path) and os.unlink(self.path))
        self.conn = db.get_conn(self.path)
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        GUARD.ensure_tables(self.conn)

    def notices(self, kind):
        return self.conn.execute(
            "SELECT * FROM crm_notifications WHERE kind=?", (kind,)
        ).fetchall()

    def test_repeated_due_followups_one_incident_no_spam_then_resolve(self):
        for n in range(4):
            cid=f"CUS-SYN-{n}"
            tid=f"TSK-SYN-{n}"
            self.conn.execute(
                "INSERT INTO customers(id,name,status) VALUES(?,?,'已发邮件')",
                (cid,cid))
            self.conn.execute(
                """INSERT INTO tasks(
                     id,customer_id,task_type,due_date,status,kind,
                     processing_state,attempt_index,next_worker_at)
                   VALUES(?,?,'lanjing_development_followup',
                          '2026-11-20 09:00:00','open','follow_up',
                          'awaiting_sent_followup_review',6,'2026-11-22 20:00:00')""",
                (tid,cid))
        first=WATCH.reconcile(self.conn,now=self.NOW)
        second=WATCH.reconcile(self.conn,now=self.NOW)
        self.assertEqual(first["followup"]["count"],4)
        self.assertTrue(first["followup"]["opened"])
        self.assertFalse(second["followup"]["opened"])
        notices=self.notices("scheduler_followup_stuck")
        self.assertEqual(len(notices),1)
        self.assertEqual(notices[0]["occurrence_count"],1)
        self.assertEqual(notices[0]["severity"],"error")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.conn.execute(
            """UPDATE tasks SET processing_state='needs_human'
               WHERE id='TSK-SYN-0'""")
        refreshed=WATCH.reconcile(self.conn,now=self.NOW)
        self.assertEqual(refreshed["followup"]["count"],3)
        current=self.notices("scheduler_followup_stuck")[0]
        self.assertEqual(current["occurrence_count"],1)
        self.assertIn("3 个",current["title"])
        self.conn.execute(
            """UPDATE tasks SET processing_state='awaiting_followup_approval'
               WHERE task_type='lanjing_development_followup'""")
        after=WATCH.reconcile(self.conn,now=self.NOW)
        self.assertTrue(after["followup"]["resolved"])
        self.assertEqual(self.notices("scheduler_followup_stuck")[0]["is_resolved"],1)

    def test_provider_failure_burst_alert_and_success_recovery(self):
        for n in range(3):
            self.conn.execute(
                """INSERT INTO provider_call_audit(
                  id,task_name,prompt_version,provider_mode,status,
                  skill_routing_version,error,started_at,created_at)
                  VALUES(?,'generate_customer_followup_v1','synthetic-v1',
                         'http','failed','synthetic-skill','timeout',
                         '2026-11-22 07:50:00','2026-11-22 07:50:00')""",
                (f"PA-SYN-{n}",))
        result=WATCH.reconcile(self.conn,now=self.NOW)
        self.assertEqual(result["provider"]["failures"],3)
        self.assertTrue(result["provider"]["opened"])
        self.assertEqual(len(self.notices("scheduler_ai_failure_burst")),1)
        # Notification timestamps use the machine clock; a fixed 09:10 would
        # precede the alert on machines already past that hour.
        activated=dt.datetime.fromisoformat(
            self.notices('scheduler_ai_failure_burst')[0]['last_occurred_at'])
        successful_at=max(activated+dt.timedelta(minutes=1),
                          dt.datetime(2026,11,22,9,10))
        self.conn.execute(
            """INSERT INTO provider_call_audit(
               id,task_name,prompt_version,provider_mode,status,
               skill_routing_version,started_at,created_at)
               VALUES('PA-SYN-OK','generate_customer_followup_v1','synthetic-v1',
                      'http','completed','synthetic-skill',?,?)""",
            (successful_at.strftime('%Y-%m-%d %H:%M:%S'),)*2)
        recovered=WATCH.reconcile(self.conn,
            now=max(successful_at+dt.timedelta(minutes=5),
                    dt.datetime(2026,11,22,9,15)))
        self.assertTrue(recovered["provider"]["resolved"])
        self.assertEqual(self.notices("scheduler_ai_failure_burst")[0]["is_resolved"],1)

    def test_copy_rejections_are_grouped_and_real_draft_proves_recovery(self):
        for n in range(3):
            cid=f"CUS-COPY-{n}"
            self.conn.execute(
                "INSERT INTO customers(id,name,status) VALUES(?,?,'待开发')",
                (cid,cid))
            self.conn.execute(
                """INSERT INTO provider_copy_yield(
                   customer_id,task_name,evidence_hash,guard_version,
                   last_outcome,reason,rejected_count,attempt_count,drafted_count,
                   last_attempt_at)
                   VALUES(?,'generate_initial_outreach_v1:central_copy_gate',
                          'fake-hash','fake-version','provider_copy_rejected',
                          'asserted_unverified_customer_demand',2,4,0,
                          '2026-11-22 07:45:00')""", (cid,))
        first=WATCH.reconcile(self.conn,now=self.NOW)
        self.assertEqual(first["zero_yield"]["affected_customers"],3)
        self.assertEqual(len(self.notices("scheduler_ai_zero_yield")),1)
        self.conn.execute(
            "UPDATE crm_notifications SET last_occurred_at='2026-11-22 08:00:00' "
            "WHERE dedupe_key=?", (WATCH.COPY_KEY,))
        self.conn.execute(
            """UPDATE provider_copy_yield
               SET last_outcome='draft_created',drafted_count=1""")
        self.conn.execute(
            """INSERT INTO email_outbox(
               id,customer_id,status,subject,ai_provider,created_at)
               VALUES('EML-SYN','CUS-COPY-0','awaiting_approval',
                      'Synthetic review','http','2026-11-22 08:10:00')""")
        recovered=WATCH.reconcile(self.conn,now=dt.datetime(2026,11,22,8,15))
        self.assertTrue(recovered["zero_yield"]["resolved"])
        self.assertEqual(self.notices("scheduler_ai_zero_yield")[0]["is_resolved"],1)

    def test_prospect_research_stall_is_hidden_when_flag_off_and_alerts_when_on(self):
        self.conn.execute(
            """INSERT INTO customers(id,name,source_primary)
               VALUES('CUS-RESEARCH-SYN','Synthetic Research','Prospect Discovery')""")
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,task_type,status,processing_state,
                                 due_date,updated_at)
               VALUES('TSK-RESEARCH-SYN','CUS-RESEARCH-SYN',
                 'prospect_business_research_v2','open','research_running',
                 '2026-11-20','2026-11-22 06:00:00')""")
        with mock.patch.dict(os.environ,{'CRM_PROSPECT_AI_RESEARCH_V2':'0'}):
            self.assertFalse(WATCH.reconcile(self.conn,now=self.NOW)
                             ['prospect_research']['enabled'])
        self.assertFalse(self.notices('scheduler_prospect_research_stalled'))
        with mock.patch.dict(os.environ,{'CRM_PROSPECT_AI_RESEARCH_V2':'1',
                   'CRM_PROSPECT_AI_RESEARCH_V2_COHORT_IDS':'CUS-RESEARCH-SYN'}):
            first=WATCH.reconcile(self.conn,now=self.NOW)['prospect_research']
            second=WATCH.reconcile(self.conn,now=self.NOW)['prospect_research']
            self.assertTrue(first['opened_stall'])
            self.assertFalse(second['opened_stall'])
            self.assertEqual(len(self.notices('scheduler_prospect_research_stalled')),1)
            self.assertIn('scheduler_prospect_research_stalled',ALERT_POLICY.ADMIN_P0_PUSH_KINDS)
            self.conn.execute(
                "UPDATE tasks SET processing_state='research_review' "
                "WHERE id='TSK-RESEARCH-SYN'")
            self.assertTrue(WATCH.reconcile(self.conn,now=self.NOW)
                            ['prospect_research']['resolved_stall'])

    def test_three_research_zero_value_failures_are_deduplicated(self):
        for i in range(3):
            self.conn.execute(
                'INSERT INTO customers(id,name,source_primary) VALUES(?,?,?)',
                (f'CUS-R{i}',f'Synthetic {i}','Prospect Discovery'))
            self.conn.execute(
                """INSERT INTO tasks(id,customer_id,task_type,status,
                   processing_state,note,updated_at) VALUES(?,?,?,
                   'open','needs_human',?,'2026-11-22 07:00:00')""",
                (f'TSK-R{i}',f'CUS-R{i}','prospect_business_research_v2',
                 '{"version":"prospect-owner-research-v2","zero_value_streak":2}'))
        with mock.patch.dict(os.environ,{'CRM_PROSPECT_AI_RESEARCH_V2':'1',
                   'CRM_PROSPECT_AI_RESEARCH_V2_COHORT_IDS':'CUS-R0,CUS-R1,CUS-R2'}):
            self.assertTrue(WATCH.reconcile(self.conn,now=self.NOW)
                            ['prospect_research']['opened_zero'])
            self.assertFalse(WATCH.reconcile(self.conn,now=self.NOW)
                             ['prospect_research']['opened_zero'])
            self.assertEqual(len(self.notices('scheduler_prospect_research_zero_yield')),1)
            self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM email_outbox')
                             .fetchone()[0],0)
            self.conn.execute(
                "UPDATE tasks SET processing_state='research_review' "
                "WHERE id='TSK-R0'")
            self.assertTrue(WATCH.reconcile(self.conn,now=self.NOW)
                            ['prospect_research']['resolved_zero'])

    def test_enabled_due_research_missing_from_two_orchestrator_cycles_alerts(self):
        self.conn.execute(
            """INSERT INTO customers(id,name,source_primary,owner_user_id)
               VALUES('CUS-DISPATCH-SYN','Synthetic Distributor',
                      'Prospect Discovery','usr_alex')""")
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,action,task_type,status,
                                  processing_state,due_date,updated_at)
               VALUES('TSK-DISPATCH-SYN','CUS-DISPATCH-SYN',?,
                      'prospect_business_research_v2','open','research_due',
                      '2026-11-20','2026-11-20 09:00:00')""",
            ('背调：核实企业业务、产品类别和采购机会；合成',))
        for idx,minute in enumerate((45,50)):
            rid=f'ORC-DISPATCH-{idx}'
            sid=f'ORS-DISPATCH-{idx}'
            finished=f'2026-11-22 07:{minute}:30'
            self.conn.execute(
                """INSERT INTO worker_orchestrator_runs(
                     id,mode,status,requested_limit,requested_by,
                     started_at,finished_at,created_at,updated_at)
                   VALUES(?,'execute','completed',5,
                          'orchestrator_background',?,?,?,?)""",
                (rid,f'2026-11-22 07:{minute}:00',finished,
                 finished,finished))
            self.conn.execute(
                """INSERT INTO worker_orchestrator_steps(
                     id,run_id,step_index,step_name,status,started_at,
                     finished_at,result_json,created_at,updated_at)
                   VALUES(?,?,6,'general_task_worker','completed',?,?,?,?,?)""",
                (sid,rid,f'2026-11-22 07:{minute}:00',finished,
                 json.dumps({'ok':True,'mode':'safe_write'}),finished,finished))
        flags={'CRM_PROSPECT_AI_RESEARCH_V2':'1',
               'CRM_PROSPECT_AI_RESEARCH_V2_COHORT_IDS':'CUS-DISPATCH-SYN'}
        with mock.patch.dict(os.environ,flags):
            first=WATCH.reconcile(self.conn,now=self.NOW)
            self.assertTrue(first['prospect_research_dispatch']['opened'])
            self.assertFalse(WATCH.reconcile(self.conn,now=self.NOW)
                             ['prospect_research_dispatch']['opened'])
            self.assertEqual(len(self.notices(
                'scheduler_prospect_research_dispatch_gap')),1)
            self.assertIn('scheduler_prospect_research_dispatch_gap',
                          ALERT_POLICY.ADMIN_P0_PUSH_KINDS)
            self.conn.execute(
                'UPDATE worker_orchestrator_steps SET result_json=? WHERE id=?',
                (json.dumps({'owner_scoped_prospect_research_v2':
                              {'enabled':True,'owner_lanes':1,'processed':1}}),
                 'ORS-DISPATCH-1'))
            recovered=WATCH.reconcile(self.conn,now=self.NOW)
            self.assertTrue(recovered['prospect_research_dispatch']['resolved'])

    def test_verified_quotes_missing_from_ledger_alert_and_resolve(self):
        ids=[]
        for n in range(3):
            cid=f'CUS-LEDGER-SYN-{n}'
            ids.append(cid)
            self.conn.execute(
                """INSERT INTO customers(id,name,source_primary)
                   VALUES(?,?,'Prospect Discovery')""",(cid,cid))
            audit={'version':'prospect-owner-research-v2',
                   'verified_first_party_evidence':[
                       {'dimension':'业务模式','excerpt':'synthetic verified quote'}],
                   'ledger':{'linked':True,'inserted':0,'duplicates':0}}
            self.conn.execute(
                """INSERT INTO tasks(id,customer_id,task_type,status,
                      processing_state,attempt_index,note,updated_at)
                   VALUES(?,?,'prospect_business_research_v2','open',
                          'research_retry_due',1,?,'2026-11-22 07:00:00')""",
                (f'TSK-LEDGER-SYN-{n}',cid,json.dumps(audit,ensure_ascii=False)))
        with mock.patch.dict(os.environ,{
                'CRM_PROSPECT_AI_RESEARCH_V2':'1',
                'CRM_PROSPECT_AI_RESEARCH_V2_COHORT_IDS':','.join(ids)}):
            first=WATCH.reconcile(self.conn,now=self.NOW)['prospect_research']
            self.assertTrue(first['opened_ledger'])
            self.assertEqual(first['ledger_gaps'],3)
            self.assertIn('scheduler_prospect_research_ledger_gap',
                          ALERT_POLICY.ADMIN_P0_PUSH_KINDS)
            self.assertFalse(WATCH.reconcile(self.conn,now=self.NOW)
                             ['prospect_research']['opened_ledger'])
            for n in range(3):
                task=f'TSK-LEDGER-SYN-{n}'
                row=self.conn.execute(
                    'SELECT note FROM tasks WHERE id=?',(task,)).fetchone()
                audit=json.loads(row['note'])
                audit['saved_evidence_replay_v2']={'at':'2026-11-22 07:59:00'}
                self.conn.execute(
                    'UPDATE tasks SET note=? WHERE id=?',
                    (json.dumps(audit,ensure_ascii=False),task))
            self.assertTrue(WATCH.reconcile(self.conn,now=self.NOW)
                            ['prospect_research']['resolved_ledger'])


    def test_quota_notice_once_and_only_resolves_after_real_probe(self):
        from pathlib import Path
        import email_ai_provider as AIP
        with tempfile.TemporaryDirectory() as td:
            settings=Path(td)/"settings.json"
            with mock.patch.object(AIP,"MODE","codex"),mock.patch.object(AIP,"RUNTIME_SETTINGS_PATH",settings):
                GUARD.trip(settings,"quota exhausted")
                self.assertTrue(WATCH._quota_notice(self.conn)["opened"])
                self.assertFalse(WATCH._quota_notice(self.conn)["opened"])
                self.assertEqual(len(self.notices("scheduler_codex_quota_wait")),1)
                GUARD.state_path(settings).unlink()
                self.assertTrue(WATCH._quota_notice(self.conn)["active"])
                GUARD.trip(settings,"quota exhausted",now=dt.datetime.now(GUARD.SHANGHAI)-dt.timedelta(hours=3))
                with GUARD.admission(settings) as probe:
                    GUARD.finish_probe(settings,probe,success=True)
                self.assertTrue(WATCH._quota_notice(self.conn)["resolved"])
                self.assertIn("scheduler_codex_quota_wait",ALERT_POLICY.ADMIN_P0_PUSH_KINDS)
                self.assertEqual(ALERT_POLICY.classify("scheduler_codex_quota_wait","warning")["action"],"alert")

if __name__ == "__main__":
    unittest.main()
