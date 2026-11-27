"""Synthetic read-only tests: no Provider, email, or real customer state."""
import sqlite3
import json
import unittest
from pathlib import Path
from datetime import date
from unittest.mock import patch

import agent_execution_audit as A


class AgentExecutionAuditTest(unittest.TestCase):
    def setUp(self):
        self.clock = patch.object(A, "_today_beijing", return_value=date(2026, 11, 21))
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE worker_orchestrator_runs(
                id TEXT,status TEXT,requested_by TEXT,started_at TEXT,
                finished_at TEXT,completed_steps INTEGER,stopped_after TEXT,error TEXT);
            CREATE TABLE worker_orchestrator_steps(
                id TEXT,run_id TEXT,step_index INTEGER,step_name TEXT,status TEXT,
                started_at TEXT,finished_at TEXT,duration_ms INTEGER,
                result_json TEXT,error TEXT);
            CREATE TABLE discovery_runs(
                id TEXT,status TEXT,created_by TEXT,started_at TEXT,completed_at TEXT,
                found_companies INTEGER,new_candidates INTEGER,
                qualified_candidates INTEGER,error TEXT,progress_json TEXT,
                funnel_stats_json TEXT);
            CREATE TABLE agent_work_runs(
                id TEXT,status TEXT,actor TEXT,acquisition_run_id TEXT,
                started_at TEXT,finished_at TEXT,requested_limit INTEGER,
                result_json TEXT);
            CREATE TABLE change_log(
                id INTEGER PRIMARY KEY,entity TEXT,entity_id TEXT,field TEXT,
                old_value TEXT,new_value TEXT,actor TEXT,reason TEXT,
                worker_run_id TEXT,changed_at TEXT);
            INSERT INTO worker_orchestrator_runs VALUES(
                'ORC-0001','completed','orchestrator_background',
                '2026-11-21 10:01:00','2026-11-21 10:01:12',12,NULL,NULL);
            INSERT INTO worker_orchestrator_steps VALUES(
                'ORS-1','ORC-0001',1,'general_task_worker','completed',
                '2026-11-21 10:01:01','2026-11-21 10:01:03',2000,
                '{}',NULL);
            INSERT INTO discovery_runs VALUES(
                'DRN-1','completed','daily_acquisition',
                '2026-11-21 10:02:00','2026-11-21 10:02:10',
                20,0,0,NULL,'{"queries":2}','{"new":0}');
            INSERT INTO agent_work_runs VALUES(
                'AWR-1','completed','daily_acquisition',NULL,
                '2026-11-21 10:03:00','2026-11-21 10:03:05',5,'{"processed":1}');
            INSERT INTO change_log VALUES(
                1,'tasks','TSK-01','status','open','done','task_worker',
                '自动完成','ORC-0001','2026-11-21 10:04:00');
            INSERT INTO change_log VALUES(
                2,'tasks','TSK-01','done_at',NULL,'2026-11-21','task_worker',
                '自动完成','ORC-0001','2026-11-21 10:04:00');
            INSERT INTO change_log VALUES(
                3,'customers','CUS-02','name','A','B','owner_manual',
                '人工维护',NULL,'2026-11-21 10:05:00');
        """)
        self.db.execute("UPDATE worker_orchestrator_steps SET result_json=? WHERE id='ORS-1'",
            (json.dumps({"counts":{"blocked":2,"candidate":1,"future":5,"needs_human":1},
                         "api_token":"do-not-leak",
                         "results":[{"customer_id":"CUS-001","email":"buyer@example.com",
                                     "body_text":"SECRET BODY","action":"deferred"}]}),))

    def tearDown(self):
        self.db.close()

    def test_all_sources_and_pagination(self):
        first = A.list_entries(self.db, "usr_alex", day="2026-11-21", limit=2)
        self.assertEqual(first["scope"], "all_company_agent_runs_admin_only")
        self.assertEqual(len(first["items"]), 2)
        self.assertTrue(first["has_more"])
        self.assertEqual(first["total"], 4)
        self.assertEqual(first["total_pages"], 2)
        self.assertEqual(first["page"], 1)
        self.assertEqual(first["retention_days"], 7)
        self.assertEqual(first["available_from"], "2026-11-15")
        self.assertEqual(first["available_to"], "2026-11-21")
        second = A.list_entries(self.db, "usr_alex", day="2026-11-21",
                                limit=2, offset=2)
        self.assertEqual(len(second["items"]), 2)
        self.assertEqual(second["page"], 2)
        self.assertFalse(second["has_more"])
        kinds = {r["source"] for r in first["items"]+second["items"]}
        self.assertEqual(kinds, {"orchestrator", "discovery", "research", "change"})
        self.assertEqual(len(A.list_entries(self.db, "usr_alex",
            day="2026-11-21", source="change")["items"]), 1)

    def test_discovery_hits_are_not_business_yield(self):
        result = A.list_entries(self.db, "usr_alex", day="2026-11-21",
                                source="discovery")
        self.assertIn("新增 0 条", result["items"][0]["outcome"])
        self.assertIn("没有新增候选", result["items"][0]["reason"])

    def test_business_language_and_empty_page(self):
        result = A.list_entries(self.db, "usr_alex", day="2026-11-21",
                                source="orchestrator")
        item = result["items"][0]
        self.assertIn("按计划检查", item["action"])
        self.assertIn("字段变更 2 条", item["result"])
        self.assertEqual(item["status_label"], "已完成")
        empty = A.list_entries(self.db, "usr_alex", day="2026-11-21",
                               source="orchestrator", offset=25)
        self.assertEqual(empty["total"], 1)
        self.assertEqual(empty["total_pages"], 1)
        self.assertEqual(empty["items"], [])

    def test_seven_day_read_window_and_detail_deny(self):
        self.assertEqual(len(A.list_entries(self.db, "usr_alex",
                         day="2026-11-15")["items"]), 0)
        with self.assertRaises(ValueError):
            A.list_entries(self.db, "usr_alex", day="2026-11-14")
        with self.assertRaises(ValueError):
            A.list_entries(self.db, "usr_alex", day="2026-11-22")
        self.db.execute("""INSERT INTO worker_orchestrator_runs VALUES
            ('ORC-OLD','completed','orchestrator_background',
             '2026-11-14 10:01:00','2026-11-14 10:01:12',12,NULL,NULL)""")
        with self.assertRaises(LookupError):
            A.entry_detail(self.db, "usr_alex", "orchestrator", "ORC-OLD")
        self.assertEqual(len(A.entry_detail(self.db, "usr_alex",
                             "orchestrator", "ORC-0001")["steps"]), 1)

    def test_summary_and_sensitive_data_redacted(self):
        detail = A.entry_detail(self.db, "usr_alex", "orchestrator", "ORC-0001")
        self.assertEqual(len(detail["steps"]), 1)
        self.assertIn("受阻 2", detail["steps"][0]["summary"])
        raw = str(detail["steps"][0]["details"])
        self.assertNotIn("do-not-leak", raw)
        self.assertNotIn("buyer@example.com", raw)
        self.assertNotIn("SECRET BODY", raw)
        self.assertIn("CUS-001", raw)
        self.assertEqual(len(detail["changes"]), 2)

    def test_compressed_snapshot_has_same_audit_detail_and_redaction(self):
        from orchestrator_log_codec import encode_step
        raw=json.dumps({"ok":True,"checked":3,"resolved_count":1,"items":[{"customer_id":"CUS-SYN","email":"synthetic@example.com","body_text":"test"*2000}]})
        self.db.execute("UPDATE worker_orchestrator_steps SET step_name='notification_cleanup',result_json=? WHERE id='ORS-1'",(raw,))
        before=A.entry_detail(self.db,"usr_alex","orchestrator","ORC-0001")
        packed=encode_step("notification_cleanup",raw)
        self.assertNotEqual(packed,raw)
        self.db.execute("UPDATE worker_orchestrator_steps SET result_json=? WHERE id='ORS-1'",(packed,))
        self.assertEqual(A.entry_detail(self.db,"usr_alex","orchestrator","ORC-0001"),before)

    def test_owner_only_and_no_mutations(self):
        before = self.db.total_changes
        with self.assertRaises(PermissionError):
            A.list_entries(self.db, "usr_iris", day="2026-11-21")
        with self.assertRaises(PermissionError):
            A.entry_detail(self.db, "usr_iris", "orchestrator", "ORC-0001")
        with self.assertRaises(ValueError):
            A.list_entries(self.db, "usr_alex", day="2026-11-21' OR 1=1")
        with self.assertRaises(ValueError):
            A.entry_detail(self.db, "usr_alex", "orchestrator", "../db")
        self.assertEqual(self.db.total_changes, before)

    def test_change_group_details(self):
        row = A.list_entries(self.db, "usr_alex", day="2026-11-21",
                             source="change")["items"][0]
        detail = A.entry_detail(self.db, "usr_alex", "change", row["id"])
        self.assertEqual(len(detail["changes"]), 2)
        self.assertEqual(detail["run"]["worker_run_id"], "ORC-0001")

    def test_admin_page_has_direct_page_jump_and_today_has_no_ledger(self):
        root = Path(__file__).resolve().parent.parent
        html = (root / "web/index.html").read_text("utf-8")
        script = (root / "web/app.js").read_text("utf-8")
        today_html = html.split('id="view-today"', 1)[1].split(
            'id="view-agentlog"', 1)[0]
        self.assertNotIn('id="agentExecutionAudit"', today_html)
        self.assertIn('data-view="agentlog" id="agentLogTab" style="display:none"', html)
        self.assertIn('id="agentAuditPageNumber"', html)
        self.assertIn('id="agentAuditJump"', html)
        self.assertIn('id="agentAuditPrev"', html)
        self.assertIn('id="agentAuditNext"', html)
        self.assertIn("function renderAgentLog()", script)
        self.assertIn('if (v === "agentlog" && currentSignedActorId !== "usr_alex")', script)


if __name__ == "__main__":
    unittest.main()
