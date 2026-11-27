import datetime
import os
import tempfile
import unittest
from unittest import mock

import db
import daily_acquisition_service as DAS


class DailyAcquisitionServiceTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="daily-acq-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.old = db.DB_PATH
        db.DB_PATH = self.path
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        self.as_of = datetime.datetime(2026, 10, 3, 9, 0, 0)

    def tearDown(self):
        self.conn.close()
        db.DB_PATH = self.old
        if os.path.exists(self.path):
            os.unlink(self.path)

    def add_customer(self, cid, *, source="Prospect Discovery", created="2026-10-03 08:00:00"):
        self.conn.execute(
            """INSERT INTO customers(
                 id,name,status,source_primary,source_ref,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?)""",
            (cid, cid, "待背调", source, "PRO-"+cid, created, created),
        )

    def add_first_touch_task(self, tid, cid, *, priority="B"):
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,kind,priority,status,is_send,
                 processing_state,task_type,created_at,updated_at
               ) VALUES(?,?,?,'action',?,'open',0,'idle','first_touch',?,?)""",
            (tid, cid, "First touch", priority, "2026-10-03 08:05:00", "2026-10-03 08:05:00"),
        )

    def add_email(self, eid, cid, tid=None, *, created="2026-10-03 08:10:00"):
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,task_id,to_addr,subject,body_text,status,
                 approval_status,content_hash,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,'awaiting_approval','awaiting_approval',?,?,?)""",
            (eid, cid, tid, "buyer@example.com", "Subject", "Body", eid+"-hash", created, created),
        )

    def add_da_discovery_run(self, rid="DRN-DA", acq="ACQ-DA", *, started="2026-10-03 07:50:00"):
        self.conn.execute(
            """INSERT INTO discovery_runs(
                 id,created_by,acquisition_run_id,status,started_at
               ) VALUES(?, 'daily_acquisition', ?, 'completed', ?)""",
            (rid, acq, started),
        )

    def add_da_research_run(self, candidate_id, *, rid="AWR-DA", acq="ACQ-DA", started="2026-10-03 08:20:00"):
        payload = ('{"results":[{"item":{"source_ref":"' + candidate_id +
                   '"},"status":"researched","research":{"accepted_contact_ids":["PC-SYNTHETIC"]}}]}')
        self.conn.execute(
            """INSERT INTO agent_work_runs(
                 id,status,requested_limit,actor,acquisition_run_id,started_at,finished_at,result_json
               ) VALUES(?,'completed',1,'daily_acquisition',?,?,?,?)""",
            (rid, acq, started, started, payload),
        )

    def test_waiting_research_attempt_is_not_counted_as_business_yield(self):
        self.conn.execute(
            """INSERT INTO agent_work_runs(
                 id,status,requested_limit,actor,acquisition_run_id,started_at,finished_at,result_json
               ) VALUES('AWR-WAIT','completed',1,'daily_acquisition','ACQ-WAIT',
                        '2026-10-03 08:20:00','2026-10-03 08:20:00',?)""",
            ('{"results":[{"item":{"source_ref":"PRO-WAIT"},"status":"waiting",'
             '"research":{"state_after":"deferred","accepted_contact_ids":[]}}]}',),
        )
        out = DAS.preview(self.conn, as_of=self.as_of)
        self.assertEqual(out['metrics']['researched'], 0)

    def test_three_waiting_attempts_raise_zero_yield_health_alert(self):
        self.conn.execute(
            """INSERT INTO agent_work_runs(
                 id,status,requested_limit,actor,acquisition_run_id,started_at,finished_at,result_json
               ) VALUES('AWR-3WAIT','completed',3,'daily_acquisition','ACQ-WAIT',
                        '2026-10-03 08:20:00','2026-10-03 08:20:00',?)""",
            ('{"results":[' + ','.join(
                '{"item":{"source_ref":"PRO-%s"},"status":"waiting"}' % i
                for i in range(3)) + ']}',),
        )
        out = DAS.preview(self.conn, as_of=self.as_of)
        self.assertEqual(out['research_yield_health']['attempted'], 3)
        self.assertTrue(out['research_yield_health']['alert'])
        self.assertFalse(out['system_health']['healthy'])
        self.assertIn('research_zero_value_3_plus_candidates', out['system_health']['reasons'])
        self.assertNotEqual(out['decision']['stop_reason'], 'system_unhealthy')

    def add_da_change(self, entity, entity_id, field, old_value, new_value, *, changed="2026-10-03 08:35:00"):
        self.conn.execute(
            """INSERT INTO change_log(
                 entity,entity_id,field,old_value,new_value,actor,reason,changed_at
               ) VALUES(?,?,?,?,?,'daily_acquisition','test',?)""",
            (entity, entity_id, field, old_value, new_value, changed),
        )

    def test_default_policy_enables_da05_email_drafts_but_never_auto_sends(self):
        out = DAS.preview(self.conn, as_of=self.as_of)
        self.assertEqual(out["policy"]["daily_discovered_target"], 20)
        self.assertEqual(out["policy"]["daily_research_hard_cap"], 50)
        self.assertNotIn("daily_first_touch_draft_target",out["policy"])
        self.assertFalse(out["acquisition_capacity"]["email_daily_limit_enabled"])
        self.assertEqual(out["metrics"]["discovered"], 0)
        self.assertEqual(out["decision"]["would_action"], "discover")
        self.assertTrue(out["execution_enabled"])
        self.assertTrue(out["safety"]["starts_discovery"])
        self.assertTrue(out["safety"]["researches_prospects"])
        self.assertTrue(out["safety"]["promotes_candidates"])
        self.assertTrue(out["safety"]["creates_outbound_drafts"])
        self.assertTrue(out["safety"]["first_touch_email_only"])
        self.assertFalse(out["safety"]["whatsapp_first_touch_enabled"])
        self.assertFalse(out["safety"]["auto_approve"])
        self.assertFalse(out["safety"]["auto_schedule"])
        self.assertFalse(out["safety"]["auto_send"])

    def test_live_metrics_cover_discovery_research_promotion_draft_reply_and_opportunity(self):
        now = "2026-10-03 08:00:00"
        self.add_da_discovery_run()
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,discovery_run_id,company_name,discovery_status,total_score,
                 contact_research_status,last_contact_research_at,
                 created_at,updated_at
               ) VALUES(
                 'PRO-M','DRN-DA','Metric Prospect','promoted_to_crm',80,
                 'contact_found','2026-10-03 08:20:00',?,?
               )""",
            (now, "2026-10-03 08:30:00"),
        )
        self.add_da_research_run("PRO-M")
        self.add_customer("CUS-M")
        self.conn.execute(
            "UPDATE prospect_candidates SET crm_customer_id='CUS-M' WHERE id='PRO-M'"
        )
        self.add_first_touch_task("TSK-M", "CUS-M")
        self.add_email("EML-M", "CUS-M", "TSK-M")
        self.add_da_change("prospect_candidates", "PRO-M", "discovery_status", "qualified", "promoted_to_crm")
        self.add_da_change("email_outbox", "EML-M", "created", None, "awaiting_approval")
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,created_at
               ) VALUES(
                 'EVT-M','CUS-M','email','in','客户回复','2026-10-03 08:40:00',
                 '2026-10-03 08:40:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO sales_opportunities(
                 id,customer_id,source_candidate_id,title,stage,priority,created_at,updated_at
               ) VALUES(
                 'OPP-M','CUS-M','PRO-M','Metric opportunity','qualified','normal',
                 '2026-10-03 08:50:00','2026-10-03 08:50:00'
               )"""
        )
        self.conn.commit()

        out = DAS.preview(self.conn, as_of=self.as_of)
        self.assertEqual(out["metrics"]["discovered"], 1)
        self.assertEqual(out["metrics"]["researched"], 1)
        self.assertEqual(out["metrics"]["qualified"], 1)
        self.assertEqual(out["metrics"]["promoted"], 1)
        self.assertEqual(out["metrics"]["first_touch_drafts"], 1)
        self.assertEqual(out["metrics"]["replies_received"], 1)
        self.assertEqual(out["metrics"]["opportunities_created"], 1)
        self.assertEqual(out["system_activity_metrics"]["discovered"], 1)
        self.assertEqual(out["system_activity_metrics"]["researched"], 1)

    def test_unrelated_high_priority_human_task_does_not_pause_first_touch(self):
        self.add_customer("CUS-FT")
        self.add_first_touch_task("TSK-FT", "CUS-FT")
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,country,target_country,
                 country_validation_status,website,domain,company_type,buyer_fit,
                 review_priority,review_tier,discovery_status,contact_research_status,
                 created_at,updated_at
               ) VALUES(
                 'PRO-R','Research Me','research me','India','India',
                 'confirmed','https://research-me.example/','research-me.example',
                 'manufacturer','target_buyer',60,'medium','discovered','not_started',
                 '2026-10-02 08:00:00','2026-10-02 08:00:00'
               )"""
        )
        self.add_customer("CUS-H", source="Manual")
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,kind,priority,status,is_send,
                 processing_state,task_type,created_at,updated_at
               ) VALUES(
                 'TSK-H','CUS-H','Review important reply','action','A','open',0,
                 'needs_human','reply_review','2026-10-03 07:00:00','2026-10-03 07:00:00'
               )"""
        )
        self.conn.commit()

        out = DAS.preview(self.conn, as_of=self.as_of)
        self.assertGreater(out["business_pressure"]["total"], 0)
        self.assertTrue(out["decision"]["draft_allowed"])
        self.assertIsNone(out["decision"]["draft_pause_reason"])
        # Research may be selected ahead of drafting when contact evidence
        # is incomplete, but another customer's human task cannot pause it.
        self.assertEqual(out["decision"]["would_action"], "research")

    def test_business_pressure_uses_reply_lifecycle_anchor_not_stale_inference(self):
        self.add_customer("CUS-STALE", source="Manual")
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,note,kind,status,is_send,
                 inferred_task_type,inference_source,inference_rule_version,
                 processing_state,created_at,updated_at
               ) VALUES(
                 'TSK-STALE','CUS-STALE','取得供应商原始测试报告',
                 '历史记录：内部复核是否有客户新回复','waiting','open',0,
                 'reply_review','rule:reply_review','task-classifier-v1',
                 'idle','2026-10-02 08:00:00','2026-10-02 08:00:00'
               )"""
        )
        self.add_customer("CUS-REAL", source="Manual")
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,note,kind,status,is_send,task_type,
                 processing_state,created_at,updated_at
               ) VALUES(
                 'TSK-REAL','CUS-REAL','处理客户新回复（Email）：Need quote',
                 '【客户新回复待处理】\n最新回复事件：EVT-REAL','action','open',0,'reply_review',
                 'idle','2026-10-03 08:00:00','2026-10-03 08:00:00'
               )"""
        )
        self.conn.commit()

        pressure = DAS._business_pressure(
            self.conn, now_value="2026-10-03 09:00:00"
        )
        self.assertEqual(pressure["reply_pending"], 1)

    def test_due_opportunity_with_healthy_scheduled_outbound_is_not_double_counted(self):
        self.add_customer("CUS-OPP", source="Manual")
        self.conn.execute(
            """INSERT INTO sales_opportunities(
                 id,customer_id,title,stage,priority,created_at,updated_at
               ) VALUES(
                 'OPP-P','CUS-OPP','Quote opportunity','quote_sample','high',
                 '2026-10-03 07:00:00','2026-10-03 07:00:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,opportunity_id,action,due_date,kind,priority,status,is_send,
                 task_type,processing_state,created_at,updated_at
               ) VALUES(
                 'TSK-OPP','CUS-OPP','OPP-P','商机无回复跟进','2026-10-03 08:00:00',
                 'follow_up','A','open',1,'opportunity_contact_followup','awaiting_approval',
                 '2026-10-03 07:00:00','2026-10-03 07:00:00'
               )"""
        )
        self.conn.commit()
        before = DAS._business_pressure(
            self.conn, now_value="2026-10-03 09:00:00"
        )
        self.assertEqual(before["due_opportunity_tasks"], 1)

        self.add_email("EML-OPP", "CUS-OPP", "TSK-OPP")
        self.conn.execute(
            """UPDATE email_outbox SET
                 status='scheduled',approval_status='approved',needs_attention=0,
                 send_at_beijing='2026-10-03 11:30',scheduled_at='2026-10-03 08:20:00'
               WHERE id='EML-OPP'"""
        )
        self.conn.commit()
        covered = DAS._business_pressure(
            self.conn, now_value="2026-10-03 09:00:00"
        )
        self.assertEqual(covered["due_opportunity_tasks"], 0)

        self.conn.execute(
            """UPDATE email_outbox SET status='failed',needs_attention=1,error='transport failed'
               WHERE id='EML-OPP'"""
        )
        self.conn.commit()
        failed = DAS._business_pressure(
            self.conn, now_value="2026-10-03 09:00:00"
        )
        self.assertEqual(failed["due_opportunity_tasks"], 1)

    def test_research_backlog_counts_only_agent_executable_lanes(self):
        now = "2026-10-02 08:00:00"
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,country,target_country,
                 country_validation_status,website,domain,company_type,buyer_fit,
                 review_priority,review_tier,contact_research_status,
                 discovery_status,created_at,updated_at
               ) VALUES(
                 'PRO-SAFE','Safe Research','safe research','India','India',
                 'confirmed','https://safe-research.example/','safe-research.example',
                 'manufacturer','target_buyer',60,'medium','not_started',
                 'discovered',?,?
               )""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,country,target_country,
                 country_validation_status,website,domain,company_type,buyer_fit,
                 review_priority,review_tier,contact_research_status,
                 discovery_status,created_at,updated_at
               ) VALUES(
                 'PRO-HUMAN','Human Review','human review','India','India',
                 'unknown','https://human-review.example/','human-review.example',
                 'unknown','unknown',20,'low','not_started',
                 'discovered',?,?
               )""",
            (now, now),
        )
        self.conn.commit()

        out = DAS.preview(self.conn, as_of=self.as_of)
        self.assertEqual(out["inventory"]["research_backlog"], 2)
        # QG-03 now routes unknown buyer-role evidence into a guarded,
        # bounded verification research pass, not premature review-triage.
        self.assertEqual(out["inventory"]["research_deep_backlog"], 2)
        self.assertEqual(out["inventory"]["research_triage_backlog"], 0)
        self.assertEqual(out["inventory"]["research_review_backlog"], 0)

    def test_p1_on_hold_rows_preserve_history_without_consuming_discovery_room(self):
        now = "2026-10-02 08:00:00"
        for i in range(39):
            self.conn.execute(
                """INSERT INTO prospect_candidates(
                     id,company_name,discovery_status,
                     contact_research_status,contact_research_attempts,
                     contact_research_outcome,created_at,updated_at
                   ) VALUES(?,?,'on_hold','review_triaged',2,
                            'relevant_no_verified_contact',?,?)""",
                (f"PRO-HOLD-{i}",f"On hold {i}",now,now),
            )
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,discovery_status,created_at,updated_at)
               VALUES('PRO-ACTIVE','Active prospect','discovered',?,?)""",
            (now,now),
        )
        self.conn.commit()
        out=DAS.preview(self.conn,as_of=self.as_of)
        self.assertEqual(out["inventory"]["discovery_backlog"],1)
        self.assertEqual(out["inventory"]["discovery_on_hold"],39)
        self.assertEqual(out["inventory"]["discovery_total_unpromoted"],40)
        self.assertIn(out["decision"]["next_lane"],("research","discover"))
        self.assertNotEqual(out["decision"]["stop_reason"],"discovery_backlog_full")
        self.assertFalse(out["safety"]["auto_send"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM prospect_candidates"
        ).fetchone()[0],40)

    def test_43_review_waiting_candidates_do_not_block_new_safe_discovery(self):
        now="2026-10-02 08:00:00"
        for i in range(43):
            self.conn.execute(
                """INSERT INTO prospect_candidates(
                     id,company_name,discovery_status,contact_research_status,
                     contact_research_attempts,created_at,updated_at)
                   VALUES(?,?,'discovered','needs_manual_review',2,?,?)""",
                (f"PRO-REVIEW-{i}",f"Review queue {i}",now,now),
            )
        self.conn.commit()
        before=self.conn.total_changes
        with mock.patch.object(DAS.AGENT_WORK,"queue_snapshot",return_value={
            "auto":[],"counts":{"review_backlog":43}
        }):
            out=DAS.preview(self.conn,as_of=self.as_of)
        self.assertEqual(self.conn.total_changes,before)
        self.assertEqual(out["inventory"]["discovery_backlog"],43)
        self.assertEqual(out["inventory"]["discovery_executable_backlog"],0)
        self.assertEqual(out["inventory"]["discovery_waiting_review_backlog"],43)
        self.assertEqual(out["inventory"]["discovery_capacity_policy"],
                         "agent_executable_lanes_v2")
        self.assertEqual(out["decision"]["would_action"],"discover")
        self.assertFalse(out["safety"]["auto_send"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM prospect_candidates WHERE discovery_status='discovered'"
        ).fetchone()[0],43)

    def test_over_500_historical_candidates_do_not_fake_full_executable_backlog(self):
        now = "2026-10-02 08:00:00"
        self.conn.executemany(
            """INSERT INTO prospect_candidates(
                 id,company_name,discovery_status,created_at,updated_at)
               VALUES(?,?,'discovered',?,?)""",
            [(f"PRO-OLD-{i}", f"Old review {i}", now, now)
             for i in range(501)],
        )
        self.conn.commit()
        with mock.patch.object(DAS.AGENT_WORK, "queue_snapshot",
                               return_value={"auto": [
                                   {"source_ref":"PRO-OLD-1","state":"gateway"},
                                   {"source_ref":"PRO-OLD-2","state":"gateway"}],
                                   "counts":{"auto":2}}):
            inventory = DAS._inventory(self.conn)
        self.assertEqual(inventory["discovery_backlog"], 501)
        self.assertEqual(inventory["discovery_executable_backlog"], 3)
        self.assertEqual(inventory["discovery_waiting_review_backlog"], 498)
        policy = DAS._normalize_policy({})
        decision = DAS._decision(
            policy=policy, metrics={"researched":0},
            deficits={"discovered":20,"researched":0,"qualified":0,
                      "promoted":0,"first_touch_drafts":0},
            inventory={**inventory,"research_backlog":0},
            pressure={"total":0},budget={"at_cap":{"total":False,"email":False}},
            capacity={"email_first_touch_allowed":True},
            health={"healthy":True},
        )
        self.assertEqual(decision["next_lane"], "discovery")

    def test_executable_queue_and_triage_budget_still_enforce_capacity(self):
        now="2026-10-02 08:00:00"
        ids=[]
        for i in range(40):
            cid=f"PRO-ACTIVE-{i}"
            ids.append(cid)
            self.conn.execute(
                """INSERT INTO prospect_candidates(
                     id,company_name,discovery_status,created_at,updated_at)
                   VALUES(?,?,'discovered',?,?)""",
                (cid,f"Active {i}",now,now),
            )
        self.conn.commit()
        with mock.patch.object(DAS.AGENT_WORK,"queue_snapshot",return_value={
            "auto":[{"source_ref":cid,"state":"contacts"} for cid in ids],
            "counts":{},
        }):
            inventory=DAS._inventory(self.conn)
        self.assertEqual(inventory["discovery_executable_backlog"],40)
        policy=DAS._normalize_policy({})
        decision=DAS._decision(
            policy=policy,metrics={"researched":0},
            deficits={"discovered":2,"researched":0,"qualified":0,
                      "promoted":0,"first_touch_drafts":0},
            inventory={**inventory,"research_backlog":0},
            pressure={"total":0},
            budget={"at_cap":{"total":False,"email":False}},
            capacity={"email_first_touch_allowed":True},
            health={"healthy":True},
        )
        self.assertEqual(decision["stop_reason"],"discovery_backlog_full")
        with mock.patch.object(DAS.AGENT_WORK,"queue_snapshot",return_value={
            "auto":[{"source_ref":cid,"state":"review_triage"} for cid in ids],
            "counts":{"review_triage":40},
        }):
            paused_triage=DAS._inventory(self.conn,triage_slots=0)
        self.assertEqual(paused_triage["discovery_executable_backlog"],0)
        self.assertEqual(paused_triage["research_triage_executable_backlog"],0)

    def test_high_priority_pressure_only_reports_attention_not_global_draft_freeze(self):
        policy = DAS._normalize_policy({})
        deficits = {
            "discovered": 20,
            "researched": 10,
            "qualified": 5,
            "promoted": 3,
            "first_touch_drafts": 3,
        }
        base = {
            "policy": policy,
            "metrics": {},
            "deficits": deficits,
            "pressure": {"total": 1},
            "budget": {"at_cap": {"total": False, "email": False}},
            "capacity": {"email_first_touch_allowed": True},
            "health": {"healthy": True},
        }

        research = DAS._decision(
            **base,
            inventory={
                "first_touch_task_backlog": 3,
                "first_touch_backlog": 0,
                "promotable_backlog": 0,
                "research_backlog": 2,
                "discovery_backlog": 1,
            },
        )
        self.assertEqual(research["would_action"], "research")
        self.assertEqual(research["next_lane"], "research")
        self.assertTrue(research["draft_allowed"])
        self.assertIsNone(research["draft_pause_reason"])

        discovery = DAS._decision(
            **base,
            inventory={
                "first_touch_task_backlog": 3,
                "first_touch_backlog": 0,
                "promotable_backlog": 0,
                "research_backlog": 0,
                "discovery_backlog": 1,
            },
        )
        self.assertEqual(discovery["mode"], "continue")
        self.assertEqual(discovery["would_action"], "discover")
        self.assertEqual(discovery["next_lane"], "discovery")
        self.assertTrue(discovery["draft_allowed"])
        self.assertIsNone(discovery["draft_pause_reason"])

        blocked = DAS._decision(
            **base,
            inventory={
                "first_touch_task_backlog": 3,
                "first_touch_backlog": 0,
                "promotable_backlog": 0,
                "research_backlog": 0,
                "discovery_backlog": policy["max_discovery_backlog"],
            },
        )
        self.assertEqual(blocked["mode"], "paused")
        self.assertEqual(blocked["would_action"], "none")
        self.assertEqual(blocked["stop_reason"], "discovery_backlog_full")
        self.assertTrue(blocked["draft_allowed"])

        # Existing approval budgets still block new drafts regardless of
        # individual unrelated CRM tasks awaiting human attention.
        at_cap = DAS._decision(
            **{**base, "budget": {"at_cap": {"total": True, "email": True}}},
            inventory={
                "first_touch_task_backlog": 3,
                "first_touch_backlog": 3,
                "promotable_backlog": 4,
                "research_backlog": 0,
                "discovery_backlog": 1,
            },
        )
        self.assertFalse(at_cap["draft_allowed"])
        self.assertEqual(at_cap["draft_pause_reason"], "approval_cap_reached")
        self.assertNotEqual(at_cap["would_action"], "prepare_first_touch")

        # Unrelated customer issues also do not block eligible promotion.
        promotable = DAS._decision(
            **base,
            inventory={
                "first_touch_backlog": 0,
                "promotable_backlog": 4,
                "research_backlog": 0,
                "discovery_backlog": 1,
            },
        )
        self.assertEqual(promotable["would_action"], "promote")

        # Any genuinely eligible first touch must still reach a draft
        # even when a DIFFERENT account has an A-grade human task.
        another_customer_draft = DAS._decision(
            **base,
            inventory={
                "first_touch_backlog": 2,
                "promotable_backlog": 0,
                "research_backlog": 0,
                "discovery_backlog": 1,
            },
        )
        self.assertEqual(another_customer_draft["would_action"], "prepare_first_touch")
        self.assertTrue(another_customer_draft["draft_allowed"])

    def test_research_continues_after_base_target_until_quality_or_hard_cap(self):
        policy = DAS._normalize_policy({})
        base = {
            "policy": policy,
            "deficits": {"discovered": 0, "researched": 0, "qualified": 5, "promoted": 3, "first_touch_drafts": 3},
            "inventory": {"first_touch_backlog": 0, "promotable_backlog": 0, "research_backlog": 10, "discovery_backlog": 40},
            "pressure": {"total": 0},
            "budget": {"at_cap": {"total": False, "email": False}},
            "capacity": {"email_first_touch_allowed": True},
            "health": {"healthy": True},
        }
        continuing = DAS._decision(**base, metrics={"researched": 10})
        self.assertEqual(continuing["would_action"], "research")
        self.assertEqual(continuing["next_lane"], "research")

        capped = DAS._decision(**base, metrics={"researched": 50})
        self.assertEqual(capped["mode"], "paused")
        self.assertEqual(capped["stop_reason"], "research_quality_cap_reached")
        exhausted = DAS._decision(**{**base,"deficits":{**base["deficits"],"discovered":20},
            "inventory":{**base["inventory"],"discovery_backlog":0}},
            metrics={"researched":0,"research_budget_consumed":50})
        self.assertEqual(exhausted["stop_reason"],"research_quality_cap_reached")
        self.assertIsNone(exhausted["next_lane"])


    def test_exhausted_configured_research_budget_does_not_block_other_lanes(self):
        policy={**DAS._normalize_policy({}),"daily_research_hard_cap":0,
                "research_budget_scope":"per_account"}
        base={
            "policy":policy,
            "metrics":{"researched":0,"research_budget_remaining":0},
            "deficits":{"discovered":10,"researched":10,"qualified":5,"promoted":3,"first_touch_drafts":3},
            "inventory":{"first_touch_backlog":1,"promotable_backlog":1,
                         "research_backlog":10,"discovery_backlog":0},
            "pressure":{"total":0},
            "budget":{"at_cap":{"total":False,"email":False}},
            "capacity":{"email_first_touch_allowed":True},
            "health":{"healthy":True},
        }
        self.assertEqual(DAS._decision(**base)["next_lane"],"first_touch_draft")
        base["inventory"]["first_touch_backlog"]=0
        self.assertEqual(DAS._decision(**base)["next_lane"],"promotion")
        base["inventory"]["promotable_backlog"]=0
        self.assertEqual(DAS._decision(**base)["next_lane"],"discovery")
        base["inventory"]["discovery_backlog"]=1000
        out=DAS._decision(**base)
        self.assertEqual(out["stop_reason"],"research_quality_cap_reached")
        self.assertTrue(out["draft_allowed"])

    def test_manual_discovery_is_system_activity_not_agent_funnel(self):
        self.conn.execute(
            """INSERT INTO discovery_runs(id,created_by,status,started_at)
               VALUES('DRN-MANUAL','manual_api','completed','2026-10-03 08:00:00')"""
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,discovery_run_id,company_name,created_at,updated_at
               ) VALUES('PRO-MANUAL','DRN-MANUAL','Manual Prospect','2026-10-03 08:10:00','2026-10-03 08:10:00')"""
        )
        self.conn.commit()
        out = DAS.preview(self.conn, as_of=self.as_of)
        self.assertEqual(out["metrics"]["discovered"], 0)
        self.assertEqual(out["system_activity_metrics"]["discovered"], 1)

    def test_acquisition_uses_last_available_email_slots_without_reserve(self):
        self.add_customer("CUS-FT")
        self.add_first_touch_task("TSK-FT", "CUS-FT")
        for i in range(7):
            cid = f"CUS-B{i}"
            self.add_customer(cid, source="Manual")
            self.add_email(f"EML-B{i}", cid, None)
        self.conn.commit()

        out = DAS.preview(self.conn, as_of=self.as_of)
        self.assertEqual(out["approval_budget"]["remaining"]["email"], 3)
        self.assertEqual(out["acquisition_capacity"]["usable_slots"]["email"], 3)
        self.assertTrue(out["decision"]["draft_allowed"])
        self.assertIsNone(out["decision"]["draft_pause_reason"])

    def test_ensure_today_run_is_idempotent_and_only_writes_summary(self):
        before_customers = self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
        before_email = self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0]
        before_wa = self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0]

        a = DAS.ensure_today_run(self.conn, as_of=self.as_of, actor="test")
        self.conn.commit()
        b = DAS.ensure_today_run(self.conn, as_of=self.as_of, actor="test")
        self.conn.commit()

        self.assertTrue(a["created"])
        self.assertFalse(b["created"])
        self.assertEqual(a["run"]["id"], b["run"]["id"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM acquisition_daily_runs").fetchone()[0],
            1,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],
            before_customers,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            before_email,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],
            before_wa,
        )
        self.assertEqual(b["run"]["target_discovered"], 20)
        self.assertEqual(b["run"]["last_action"], "read_model_refresh")

    def test_refresh_today_run_updates_actual_counts_without_duplicate_run(self):
        first = DAS.ensure_today_run(self.conn, as_of=self.as_of)
        self.conn.commit()
        self.add_da_discovery_run("DRN-REFRESH", first["run"]["id"], started="2026-10-03 09:30:00")
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,discovery_run_id,company_name,created_at,updated_at
               ) VALUES('PRO-NEW','DRN-REFRESH','New Prospect','2026-10-03 10:00:00','2026-10-03 10:00:00')"""
        )
        self.conn.commit()
        second = DAS.ensure_today_run(self.conn, as_of=self.as_of)
        self.conn.commit()

        self.assertEqual(first["run"]["id"], second["run"]["id"])
        self.assertEqual(second["run"]["actual_discovered"], 1)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM acquisition_daily_runs").fetchone()[0],
            1,
        )

    def test_existing_daily_run_freezes_policy_for_that_business_day(self):
        first = DAS.ensure_today_run(self.conn, as_of=self.as_of)
        self.conn.commit()
        self.conn.execute(
            """INSERT INTO discovery_settings(setting_key,value_json,updated_at)
               VALUES('daily_acquisition_v1','{"daily_discovered_target":99}','2026-10-03 10:00:00')
               ON CONFLICT(setting_key) DO UPDATE SET
                 value_json=excluded.value_json,updated_at=excluded.updated_at"""
        )
        self.conn.commit()

        second = DAS.ensure_today_run(self.conn, as_of=self.as_of)
        self.conn.commit()
        self.assertEqual(first["run"]["id"], second["run"]["id"])
        self.assertEqual(second["run"]["target_discovered"], 20)
        self.assertEqual(second["preview"]["policy"]["daily_discovered_target"], 20)
        self.assertTrue(second["preview"]["configured_policy_changed"])

    def test_runtime_failure_fail_closes_decision(self):
        runtime = {
            "schema_ready": True,
            "background_enabled": True,
            "background_running": False,
            "last_run": {"status": "completed"},
            "legacy_workers": {"conflict_free": True},
            "safety": {
                "auto_approve": False,
                "auto_schedule": False,
                "auto_send": False,
                "linkedin_auto_message": False,
            },
        }
        out = DAS.preview(self.conn, as_of=self.as_of, runtime=runtime)
        self.assertEqual(out["decision"]["mode"], "paused")
        self.assertEqual(out["decision"]["stop_reason"], "system_unhealthy")
        self.assertIn("orchestrator_not_running", out["system_health"]["reasons"])


if __name__ == "__main__":
    unittest.main()
