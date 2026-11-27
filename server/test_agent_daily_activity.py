import os
import tempfile
import unittest

import db
import queries as Q


class AgentDailyActivityTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="agent-daily-activity-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-DA1','Daily Agent Co','跟进中',
                      '2026-10-02 08:00:00','2026-10-02 08:00:00')"""
        )
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,action,status,created_at,updated_at)
               VALUES('TSK-DA1','CUS-DA1','自动维护','open',
                      '2026-10-02 08:00:00','2026-10-02 08:00:00')"""
        )
        self.conn.execute(
            """INSERT INTO worker_orchestrator_runs(
                 id,mode,status,requested_limit,requested_by,started_at,finished_at,
                 completed_steps,result_json,created_at,updated_at
               ) VALUES(
                 'ORC-DA1','execute','completed',5,'orchestrator_background',
                 '2026-10-02 09:00:00','2026-10-02 09:00:02',
                 9,'{}','2026-10-02 09:00:00','2026-10-02 09:00:02'
               )"""
        )
        self.conn.execute(
            """INSERT INTO worker_orchestrator_runs(
                 id,mode,status,requested_limit,requested_by,started_at,finished_at,
                 completed_steps,result_json,created_at,updated_at
               ) VALUES(
                 'ORC-MANUAL','execute','completed',5,'web',
                 '2026-10-02 09:05:00','2026-10-02 09:05:01',
                 9,'{}','2026-10-02 09:05:00','2026-10-02 09:05:01'
               )"""
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _change(self, field, old, new, *, run_id=None, actor="system",
                reason="自动关闭已满足待办", at="2026-10-02 09:10:00"):
        self.conn.execute(
            """INSERT INTO change_log(
                 entity,entity_id,field,old_value,new_value,actor,reason,
                 worker_run_id,evidence_json,changed_at
               ) VALUES('tasks','TSK-DA1',?,?,?,?,?,?,?,?)""",
            (field, old, new, actor, reason, run_id, "{}", at),
        )
        self.conn.commit()

    def test_only_background_run_changes_are_counted_and_grouped(self):
        self._change("status", "open", "done", run_id="ORC-TEST-1")
        self._change("done_at", None, "2026-10-02 09:10:00", run_id="ORC-TEST-1")
        self._change(
            "priority", "B", "A", run_id=None, actor="web",
            reason="人工修改", at="2026-10-02 09:11:00",
        )

        out = Q.agent_daily_activity(self.conn, date="2026-10-02")
        self.assertTrue(out["read_only"])
        self.assertEqual(out["counts"]["actions"], 1)
        self.assertEqual(out["counts"]["field_changes"], 2)
        self.assertEqual(out["counts"]["affected_customers"], 1)
        self.assertEqual(out["counts"]["runs_with_changes"], 1)
        self.assertEqual(out["counts"]["orchestrator_runs"], 1)
        self.assertEqual(out["counts"]["completed_runs"], 1)
        self.assertEqual(out["counts"]["failed_runs"], 0)
        self.assertEqual(out["latest_run_at"], "2026-10-02 09:00:00")
        self.assertEqual(len(out["items"]), 1)
        item = out["items"][0]
        self.assertEqual(item["worker_run_id"], "ORC-TEST-1")
        self.assertEqual(item["customer_id"], "CUS-DA1")
        self.assertEqual(item["customer_name"], "Daily Agent Co")
        self.assertEqual(item["field_changes"], 2)
        self.assertIn("status", item["fields"])
        self.assertEqual(item["summary"], "自动关闭已满足待办")

    def test_false_provider_retries_and_fix_are_audit_not_business_yield(self):
        self._change(
            "processing_state","claimed","idle",run_id="ORC-DA1",
            reason=("General Task Worker：周期跟进 Provider 失败，"
                    "第2次自动重试；120分钟后继续，不转人工"),
            at="2026-10-02 09:12:00")
        self._change(
            "next_worker_at","2026-10-02 11:00","2026-10-02 09:15",
            run_id="ORC-DA1",actor="task_worker_4192_retry_recovery",
            reason="旧 4192 已核实 Alex 真实发送线程误判为其他邮箱；撤销虚假 Provider 退避",
            at="2026-10-02 09:15:00")
        out=Q.agent_daily_activity(self.conn,date="2026-10-02")
        self.assertEqual(out["counts"]["nonproductive_provider_retry_logs_excluded"],2)
        self.assertEqual(out["counts"]["actions"],0)
        self.assertEqual(out["counts"]["field_changes"],0)
        self.assertEqual(out["counts"]["raw_field_changes"],0)
        self.assertEqual(out["counts"]["audit_raw_field_changes"],2)
        self.assertEqual(out["counts"]["runs_with_changes"],0)
        self.assertEqual(out["recent_runs"][0]["effective_actions"],0)
        self.assertEqual(out["items"],[])

    def test_identical_cross_run_actions_are_collapsed_but_audit_count_is_preserved(self):
        reason = "General Task Worker：waiting/no-reply 缺少可靠实发证据，转人工核验"
        self._change(
            "processing_state", "claimed", "needs_human",
            run_id="ORC-LOOP-1", reason=reason, at="2026-10-02 09:10:00",
        )
        self._change(
            "processing_state", "claimed", "needs_human",
            run_id="ORC-LOOP-2", reason=reason, at="2026-10-02 09:20:00",
        )
        out = Q.agent_daily_activity(self.conn, date="2026-10-02")
        self.assertEqual(out["counts"]["actions"], 1)
        self.assertEqual(out["counts"]["raw_actions"], 2)
        self.assertEqual(out["counts"]["suppressed_duplicate_actions"], 1)
        self.assertEqual(out["counts"]["field_changes"], 1)
        self.assertEqual(out["counts"]["raw_field_changes"], 2)
        self.assertEqual(len(out["items"]), 1)
        item = out["items"][0]
        self.assertEqual(item["repeat_count"], 2)
        self.assertEqual(item["changed_at"], "2026-10-02 09:20:00")
        self.assertEqual(item["first_at"], "2026-10-02 09:10:00")
        self.assertEqual(set(item["worker_run_ids"]), {"ORC-LOOP-1", "ORC-LOOP-2"})

    def test_same_opportunity_recreated_task_ids_are_semantically_collapsed(self):
        self.conn.execute(
            """INSERT INTO sales_opportunities(
                 id,customer_id,title,stage,priority,created_at,updated_at
               ) VALUES(
                 'OPP-DA1','CUS-DA1','Quote request','qualified','high',
                 '2026-10-02 08:30:00','2026-10-02 08:30:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,opportunity_id,action,status,task_type,
                 created_at,updated_at
               ) VALUES(
                 'TSK-DA2','CUS-DA1','OPP-DA1','准备报价/样品/技术资料','done',
                 'opportunity_prepare_quote_sample',
                 '2026-10-02 09:20:00','2026-10-02 09:20:01'
               )"""
        )
        self.conn.execute(
            """UPDATE tasks
               SET opportunity_id='OPP-DA1',
                   task_type='opportunity_prepare_quote_sample',
                   action='准备报价/样品/技术资料',
                   status='done',created_at='2026-10-02 09:10:00'
               WHERE id='TSK-DA1'"""
        )
        reason = (
            "opportunity-task-materializer-v1: Opportunity OPP-DA1 / qualified / "
            "next_best_action=prepare_quote_sample 物化为结构化执行 Task；未创建外发"
        )
        self.conn.execute(
            """INSERT INTO change_log(
                 entity,entity_id,field,old_value,new_value,actor,reason,
                 worker_run_id,evidence_json,changed_at
               ) VALUES(
                 'tasks','TSK-DA1','status',NULL,'open','opportunity_task_worker',
                 ?,'ORC-LOOP-A','{}','2026-10-02 09:10:00'
               )""",
            (reason,),
        )
        self.conn.execute(
            """INSERT INTO change_log(
                 entity,entity_id,field,old_value,new_value,actor,reason,
                 worker_run_id,evidence_json,changed_at
               ) VALUES(
                 'tasks','TSK-DA2','status',NULL,'open','opportunity_task_worker',
                 ?,'ORC-LOOP-B','{}','2026-10-02 09:20:00'
               )""",
            (reason,),
        )
        self.conn.commit()

        out = Q.agent_daily_activity(self.conn, date="2026-10-02")
        materialized = [
            x for x in out["items"]
            if "opportunity-task-materializer-v1" in str(x.get("summary") or "")
        ]
        self.assertEqual(len(materialized), 1)
        self.assertEqual(materialized[0]["repeat_count"], 2)
        self.assertEqual(materialized[0]["opportunity_id"], "OPP-DA1")
        self.assertEqual(
            set(materialized[0]["worker_run_ids"]), {"ORC-LOOP-A", "ORC-LOOP-B"}
        )

    def test_canceled_materializer_task_fake_creation_is_excluded_not_hidden(self):
        """A cancelled 2-day-old task cannot be newly 'created' 100 times."""
        self.conn.execute("""INSERT INTO sales_opportunities(
            id,customer_id,title,stage,created_at,updated_at)
            VALUES('OPP-FAKE','CUS-DA1','Synthetic quote','quote_sample',
                   '2026-09-30','2026-09-30')""")
        self.conn.execute("""UPDATE tasks SET opportunity_id='OPP-FAKE',
            status='cancelled',task_type='opportunity_explicit_action'
            WHERE id='TSK-DA1'""")
        reason=("opportunity-task-materializer-v1：Opportunity OPP-FAKE "
                "/ quote_sample / next_best_action=explicit_next_action "
                "物化为结构化执行 Task；未创建外发")
        for j in range(4):
            self.conn.execute("""INSERT INTO change_log(
              entity,entity_id,field,old_value,new_value,actor,reason,
              worker_run_id,changed_at) VALUES(
              'tasks','TSK-DA1','status',NULL,'open','opportunity_task_worker',?,?,?)""",
              (reason,f"ORC-FAKE-{j}",f"2026-10-02 09:{12+j:02d}:00"))
        self.conn.commit()
        out=Q.agent_daily_activity(self.conn,date="2026-10-02")
        self.assertEqual(out["counts"]["phantom_materializer_logs_excluded"],4)
        self.assertEqual(out["counts"]["actions"],0)
        self.assertEqual(out["counts"]["runs_with_changes"],0)
        self.assertEqual(out["counts"]["audit_runs_with_changes"],4)
        self.assertEqual(out["items"],[])

    def test_three_reply_closed_company_research_loops_are_not_counted_as_agent_work(self):
        """Past audit is kept, while loop churn is excluded from useful KPIs."""
        self.conn.execute(
            """INSERT INTO sales_opportunities(
                 id,customer_id,title,stage,priority,created_at,updated_at)
               VALUES('OPP-LOOP','CUS-DA1','Quote','quote_sample','normal',
                      '2026-10-01 10:00:00','2026-10-01 10:00:00')"""
        )
        for i in range(3):
            task_id=f"TSK-LOOP-{i}"
            at=f"2026-10-02 09:{10+i*10:02d}:00"
            self.conn.execute(
                """INSERT INTO tasks(
                     id,customer_id,opportunity_id,task_type,action,status,
                     created_at,updated_at,done_at
                   ) VALUES(?, 'CUS-DA1','OPP-LOOP',
                            'opportunity_research_company','补齐公司与应用背调',
                            'done',?,?,?)""",
                (task_id,at,at,at),
            )
            self.conn.execute(
                """INSERT INTO change_log(
                     entity,entity_id,field,old_value,new_value,actor,reason,
                     worker_run_id,evidence_json,changed_at
                   ) VALUES('tasks',?,'status',NULL,'open',
                            'opportunity_task_worker',
                            'opportunity-task-materializer-v1: Opportunity OPP-LOOP 研究背调',
                            ?, '{}', ?)""",
                (task_id,f'ORC-LOOP-{i}',at),
            )
            self.conn.execute(
                """INSERT INTO change_log(
                     entity,entity_id,field,old_value,new_value,actor,reason,
                     worker_run_id,evidence_json,changed_at
                   ) VALUES('tasks',?,'status','open','done','task_worker',
                            'General Task Worker：客户已真实回复 EVT-OLD，原等待/无回复条件失效',
                            ?, '{}', ?)""",
                (task_id,f'ORC-LOOP-{i}',at),
            )
        self.conn.commit()
        out=Q.agent_daily_activity(self.conn,date='2026-10-02')
        self.assertEqual(out['counts']['actions'],0)
        self.assertEqual(out['counts']['raw_actions'],0)
        self.assertEqual(out['counts']['affected_entities'],0)
        self.assertEqual(out['counts']['invalid_loop_tasks_excluded'],3)
        self.assertEqual(out['counts']['invalid_loop_records_excluded'],6)
        self.assertEqual(out['counts']['invalid_loop_field_changes_excluded'],6)
        self.assertEqual(out['counts']['audit_raw_actions'],6)
        self.assertEqual(out['counts']['audit_raw_field_changes'],6)
        self.assertEqual(len(out['items']),0)
        self.assertEqual(self.conn.execute(
            """SELECT COUNT(*) FROM change_log WHERE entity_id LIKE 'TSK-LOOP-%'"""
        ).fetchone()[0],6)

    def test_followup_generation_uses_customer_name_instead_of_fup_id(self):
        now = "2026-10-02 09:15:00"
        self.conn.execute(
            """INSERT INTO email_followup_generation(
                 id,task_id,customer_id,provider,model,prompt_version,input_hash,
                 status,summary,created_at,updated_at
               ) VALUES(
                 'FUP-DA1','TSK-DA1','CUS-DA1','codex','gpt-test','followup-v1','hash-da1',
                 'drafted','半自动跟进待办 TSK-DA1；不自动批准/发送',?,?
               )""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO change_log(
                 entity,entity_id,field,old_value,new_value,actor,reason,
                 worker_run_id,evidence_json,changed_at
               ) VALUES(
                 'email_followup_generation','FUP-DA1','status','running','drafted',
                 'general_task_worker','半自动跟进待办 TSK-DA1；不自动批准/发送',
                 'ORC-FUP-1','{}','2026-10-02 09:15:00'
               )"""
        )
        self.conn.commit()

        out = Q.agent_daily_activity(self.conn, date="2026-10-02")
        item = next(x for x in out["items"] if x["entity_id"] == "FUP-DA1")
        self.assertEqual(item["customer_id"], "CUS-DA1")
        self.assertEqual(item["customer_name"], "Daily Agent Co")
        self.assertEqual(item["task_id"], "TSK-DA1")
        self.assertEqual(item["entity_subtitle"], "跟进草稿生成")

    def test_followup_generation_and_outbox_collapse_to_one_business_action(self):
        now = "2026-10-02 09:16:00"
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,task_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,created_at,updated_at
               ) VALUES(
                 'EML-DA2','CUS-DA1','TSK-DA1','buyer@example.com','Follow up','Body',
                 'awaiting_approval','awaiting_approval','hash-da2',?,?
               )""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO email_followup_generation(
                 id,task_id,customer_id,provider,model,prompt_version,input_hash,
                 status,summary,outbox_id,created_at,updated_at
               ) VALUES(
                 'FUP-DA2','TSK-DA1','CUS-DA1','codex','gpt-test','followup-v1','hash-da2',
                 'drafted','半自动跟进待办 TSK-DA1；不自动批准/发送','EML-DA2',?,?
               )""",
            (now, now),
        )
        for entity, entity_id, field, old, new, reason in [
            ('email_followup_generation','FUP-DA2','status','running','drafted',
             '半自动跟进待办 TSK-DA1；不自动批准/发送'),
            ('email_outbox','EML-DA2','created',None,'awaiting_approval',
             '半自动跟进生成，来源待办 TSK-DA1；必须人工批准'),
        ]:
            self.conn.execute(
                """INSERT INTO change_log(
                     entity,entity_id,field,old_value,new_value,actor,reason,
                     worker_run_id,evidence_json,changed_at
                   ) VALUES(?,?,?,?,?,'general_task_worker',?,'ORC-FUP-2','{}',?)""",
                (entity, entity_id, field, old, new, reason, now),
            )
        self.conn.commit()

        out = Q.agent_daily_activity(self.conn, date="2026-10-02")
        items = [x for x in out["items"] if x.get("activity_kind") == "followup_draft"]
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["customer_name"], "Daily Agent Co")
        self.assertEqual(item["summary"], "已生成半自动跟进草稿，等待人工审批")
        self.assertEqual(item["repeat_count"], 1)
        self.assertEqual(item.get("component_count"), 2)
        self.assertEqual(item["entity_subtitle"], "邮件跟进")

    def test_internal_gate_and_reply_analysis_resolve_to_customer_name(self):
        now = "2026-10-02 09:17:00"
        self.conn.execute(
            """INSERT INTO task_gates(
                 id,task_id,customer_id,gate_type,gate_source,status,
                 entered_at,last_checked_at,created_at,updated_at
               ) VALUES('GAT-DA1','TSK-DA1','CUS-DA1','no_valid_email','test','open',?,?,?,?)""",
            (now, now, now, now),
        )
        self.conn.execute(
            """INSERT INTO email_inbound(
                 id,imap_folder,imap_uidvalidity,imap_uid,kind,match_status,customer_id
               ) VALUES('INB-DA1','INBOX','','1','normal','matched','CUS-DA1')"""
        )
        self.conn.execute(
            """INSERT INTO email_reply_analysis(
                 id,inbound_id,customer_id,provider,model,prompt_version,input_hash,status,
                 created_at,updated_at
               ) VALUES('AIR-DA1','INB-DA1','CUS-DA1','codex','gpt-test','reply-v1','hash-air',
                        'completed',?,?)""",
            (now, now),
        )
        for entity, entity_id, reason in [
            ('task_gates','GAT-DA1','P4 Gate 建立：no_valid_email / test'),
            ('email_reply_analysis','AIR-DA1','AI分析客户回复 INB-DA1；AI结论仅作建议'),
        ]:
            self.conn.execute(
                """INSERT INTO change_log(
                     entity,entity_id,field,old_value,new_value,actor,reason,
                     worker_run_id,evidence_json,changed_at
                   ) VALUES(?,?,'status',NULL,'open','system',?,'ORC-MAP-1','{}',?)""",
                (entity, entity_id, reason, now),
            )
        self.conn.commit()

        out = Q.agent_daily_activity(self.conn, date="2026-10-02")
        mapped = [x for x in out["items"] if x["entity_id"] in {"GAT-DA1", "AIR-DA1"}]
        self.assertEqual(len(mapped), 2)
        self.assertTrue(all(x["customer_name"] == "Daily Agent Co" for x in mapped))
        summaries = {x["summary"] for x in mapped}
        self.assertIn("已建立联系方式恢复门禁，避免无效重复触达", summaries)
        self.assertIn("已完成客户回复 AI 分析，等待人工复核", summaries)

    def test_prospect_activity_uses_company_label_and_business_object_count(self):
        now = "2026-10-02 08:00:00"
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,website,domain,discovery_status,created_at,updated_at
               ) VALUES('PRO-DA1','Prospect Polymer Co','prospect polymer co',
                        'https://prospect.example','prospect.example','on_hold',?,?)""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO change_log(
                 entity,entity_id,field,old_value,new_value,actor,reason,
                 worker_run_id,evidence_json,changed_at
               ) VALUES(
                 'prospect_candidates','PRO-DA1','discovery_status','discovered','on_hold',
                 'agent_review_triage','Agent review-triage 自动转低频/延期',
                 'ORC-PROSPECT-1','{}','2026-10-02 09:30:00'
               )"""
        )
        self.conn.commit()
        out = Q.agent_daily_activity(self.conn, date="2026-10-02")
        item = next(x for x in out["items"] if x["entity_id"] == "PRO-DA1")
        self.assertEqual(item["entity_label"], "Prospect Polymer Co")
        self.assertEqual(item["summary"], "潜客自动暂缓：等待后续复核")
        self.assertEqual(out["counts"]["affected_entities"], 1)
        self.assertEqual(out["counts"]["affected_customers"], 0)

    def test_listicle_prospect_activity_shows_domain_not_seo_title(self):
        now = "2026-10-02 08:00:00"
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,website,domain,discovery_status,created_at,updated_at
               ) VALUES('PRO-DA2','Top 7 Reputable Plastic Additives Companies in Vietnam',
                        'top 7 reputable plastic additives companies in vietnam',
                        'https://en.vnapex.com/','vnapex.com','on_hold',?,?)""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO change_log(
                 entity,entity_id,field,old_value,new_value,actor,reason,
                 worker_run_id,evidence_json,changed_at
               ) VALUES(
                 'prospect_candidates','PRO-DA2','discovery_status','discovered','on_hold',
                 'agent_review_triage','Agent review-triage 自动转低频/延期',
                 'ORC-PROSPECT-2','{}','2026-10-02 09:31:00'
               )"""
        )
        self.conn.commit()
        out = Q.agent_daily_activity(self.conn, date="2026-10-02")
        item = next(x for x in out["items"] if x["entity_id"] == "PRO-DA2")
        self.assertEqual(item["entity_label"], "vnapex.com（主体名待核验）")
        self.assertEqual(
            Q._agent_activity_entity_label({
                "entity_label": "Skip to main content Masterbatch Manufacturer & Suppliers | Colloids Ltd",
                "entity_domain": "colloids.com",
            }),
            "colloids.com（主体名待核验）",
        )

    def test_other_dates_are_excluded(self):
        self._change(
            "status", "open", "done", run_id="ORC-OLD",
            at="2026-10-01 23:59:59",
        )
        out = Q.agent_daily_activity(self.conn, date="2026-10-02")
        self.assertEqual(out["counts"]["actions"], 0)
        self.assertEqual(out["items"], [])

    def test_completed_no_change_runs_are_visible_without_fake_business_actions(self):
        self.conn.execute(
            """INSERT INTO worker_orchestrator_runs(
                 id,mode,status,requested_limit,requested_by,started_at,
                 finished_at,completed_steps,result_json,created_at,updated_at)
               VALUES('ORC-DA2','execute','completed',5,
                      'orchestrator_background','2026-10-02 17:30:00',
                      '2026-10-02 17:30:19',11,'{}',
                      '2026-10-02 17:30:00','2026-10-02 17:30:19')"""
        )
        self.conn.commit()
        before = self.conn.total_changes
        out = Q.agent_daily_activity(self.conn, date="2026-10-02")
        self.assertEqual(self.conn.total_changes, before)
        self.assertEqual(out["counts"]["actions"], 0)
        self.assertEqual(out["items"], [])
        self.assertEqual(out["recent_runs"][0]["id"], "ORC-DA2")
        self.assertEqual(out["recent_runs"][0]["effective_actions"], 0)
        self.assertEqual(out["recent_runs"][0]["completed_steps"], 11)
        self.assertEqual(out["recent_runs"][0]["finished_at"], "2026-10-02 17:30:19")
        self.assertNotIn("ORC-MANUAL", [r["id"] for r in out["recent_runs"]])

    def test_run_log_outcomes_and_failures_keep_separate_meanings(self):
        self._change("status", "open", "done", run_id="ORC-DA1",
                     at="2026-10-02 09:00:01")
        self.conn.execute(
            """INSERT INTO worker_orchestrator_runs(
                 id,mode,status,requested_limit,requested_by,started_at,
                 finished_at,completed_steps,stopped_after,error,result_json,
                 created_at,updated_at)
               VALUES('ORC-FAILED','execute','failed',5,
                      'orchestrator_background','2026-10-02 10:00:00',
                      '2026-10-02 10:00:12',3,'general_task_worker',
                      'synthetic failure','{}','2026-10-02 10:00:00',
                      '2026-10-02 10:00:12')"""
        )
        self.conn.commit()
        out = Q.agent_daily_activity(self.conn, date="2026-10-02")
        self.assertEqual(out["counts"]["actions"], 1)
        self.assertEqual(out["recent_runs"][0]["status"], "failed")
        self.assertEqual(out["recent_runs"][0]["effective_actions"], 0)
        self.assertEqual(out["recent_runs"][0]["stopped_after"], "general_task_worker")
        self.assertEqual(out["recent_runs"][1]["id"], "ORC-DA1")
        self.assertEqual(out["recent_runs"][1]["effective_actions"], 1)

    def test_run_history_uses_selected_day_and_is_bounded(self):
        for i in range(11):
            t=f"2026-10-02 18:{i:02d}:00"
            self.conn.execute(
                """INSERT INTO worker_orchestrator_runs(
                     id,mode,status,requested_limit,requested_by,started_at,
                     finished_at,completed_steps,result_json,created_at,updated_at)
                   VALUES(?, 'execute','completed',5,'orchestrator_background',
                          ?,?,11,'{}',?,?)""",
                (f"ORC-EXTRA-{i}",t,t,t,t),
            )
        self.conn.commit()
        out = Q.agent_daily_activity(self.conn,date="2026-10-02")
        self.assertEqual(len(out["recent_runs"]), 8)
        self.assertEqual(out["recent_runs"][0]["id"], "ORC-EXTRA-10")
        self.assertEqual(out["recent_runs"][-1]["id"], "ORC-EXTRA-3")
        other = Q.agent_daily_activity(self.conn,date="2026-10-03")
        self.assertEqual(other["recent_runs"], [])


if __name__ == "__main__":
    unittest.main()
