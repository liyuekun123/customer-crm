"""Synthetic read-only tests: no Provider, email, or real customer state."""
import sqlite3
import json
import unittest
import tempfile
import os
from datetime import datetime, timezone
from unittest.mock import Mock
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

    def test_runtime_ledger_default_closed_and_provider_observation(self):
        self.db.executescript("""
          CREATE TABLE provider_call_audit(id TEXT,task_name TEXT,prompt_version TEXT,
            provider_mode TEXT,model TEXT,status TEXT,customer_id TEXT,crm_task_id TEXT,
            prospect_candidate_id TEXT,receipt_source TEXT,receipt_id TEXT,error TEXT,
            started_at TEXT,finished_at TEXT,skill_routing_json TEXT);
        """)
        route={"research_mode":"crm_supplied_evidence",
               "observed_research_activity":{"opened_originals":2,"source_attempts":3,"status":"completed"},
               "research":{"web_calls":99,"prompt":"PRIVATE MODEL CLAIM"}}
        self.db.execute("INSERT INTO provider_call_audit VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("AUD-1","research_prospect_business_v2","v","http","agnes-3.0-flash","completed",
            "CUS-SYN","TASK-SYN",None,"cached","r","password=synthetic-value",
            "2026-11-21 10:00:00","2026-11-21 10:00:01",json.dumps(route)))
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0","CRM_ISOLATED_AGENT_AUDIT_ROOT":"/not-opened"}):
            self.assertFalse(A.list_entries(self.db,"usr_alex",day="2026-11-21",source="agent_runtime")["enabled"])
        out=A.entry_detail(self.db,"usr_alex","provider","AUD-1")
        measured=out["run"]["observed_research"]
        self.assertEqual(measured["mode"],"crm_supplied_evidence")
        self.assertEqual(measured["opened_originals"],2)
        self.assertIsNone(measured["web_calls"])
        self.assertNotIn("PRIVATE MODEL CLAIM",str(out))
        self.assertNotIn("synthetic-value",str(out))
        listed=A.list_entries(self.db,"usr_alex",day="2026-11-21",source="provider")
        self.assertNotIn("synthetic-value",str(listed))


class RuntimeExecutionAuditTests(unittest.TestCase):
    def setUp(self):
        from agent_runtime_audit import AuditStore
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.store=AuditStore(self.root/"audit")
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)

    def run_case(self,*,task_id="TASK-AUDIT",timeout=False,crash=False,store=None):
        from agent_research_loop import ResearchLoop
        from agent_contracts import Status
        from agent_provider_adapter import FUNCTION,TransportFailure
        from test_agent_research_loop import req,build_tools,response,Crash
        from test_agent_provider_adapter import emit_final
        from test_agent_web_tools import URL,page,network,Response
        from test_agent_session_receipt import policy
        from test_agent_evidence import att
        r=req(task_id=task_id)
        tools,search,fetch=build_tools(r)
        transport,network_log=network(Response(body=b"<p>Synthetic Buyer manufactures polymers. PRIVATE SOURCE BODY</p>"))
        tools.web.transport=transport
        model=Mock(side_effect=TransportFailure("timeout") if timeout else [
            response(FUNCTION,"a","open_webpage",url=URL),
            response(FUNCTION,"b","open_webpage",url=URL),
            emit_final(FUNCTION,{"summary":"PRIVATE MODEL RESULT","research":{"status":"completed"}})])
        hook=(lambda phase: (_ for _ in ()).throw(Crash()) if phase=="model_received" else None) if crash else None
        loop=ResearchLoop(journal_root=self.root/"journal",mock_transport=model,gateway=tools,
            authorize=lambda *a:True,project_context=lambda _:{"private":"PRIVATE PROMPT DATA"},
            isolated_test_enabled=True,budget_policy=policy(r),business_admit=lambda *a:True,
            source_reserve=lambda *a:True,evidence_attestation=att(r),checkpoint_hook=hook,
            audit_store=store or self.store)
        if crash:
            with self.assertRaises(Crash):loop.run(r)
            partial=self.store.detail(r.owner_user_id,r.logical_request_id,authorize=lambda *a:True)
            self.assertEqual(partial["status"],"incomplete")
            loop.checkpoint_hook=None
        result=loop.run(r)
        return r,loop,result,model,network_log

    def test_multiround_receipts_cache_and_safe_metadata(self):
        from agent_contracts import Status
        from agent_runtime_audit import aggregate
        r,loop,result,model,network=self.run_case()
        self.assertEqual(result.status,Status.COMPLETED,result.error_code)
        row=self.store.detail(r.owner_user_id,r.logical_request_id,authorize=lambda *a:True)
        s=row["summary"]
        self.assertEqual(s["model_receipts_received"],3)
        self.assertEqual(s["tool_completed_unique"],2)
        self.assertEqual(s["tool_cache_reuse"],1)
        self.assertEqual(s["opened_originals"],1)
        self.assertEqual(s["source_attempts_reserved"],1)
        self.assertIsNone(s["actual_cost"])
        self.assertIsNone(s["actual_paid_calls"])
        self.assertEqual(sum(x[0]=="request" for x in network),1)
        self.assertEqual(len([e for e in row["trace"] if e["phase"]=="model_received" and e["receipt_id"]]),3)
        raw=(self.store.root/(r.logical_request_id+".json")).read_text()
        for private in ("PRIVATE SOURCE BODY","PRIVATE PROMPT DATA","PRIVATE MODEL RESULT","https://synthetic.example/"):
            self.assertNotIn(private,raw)
        metrics=aggregate([row,row])[0]
        self.assertEqual(metrics["sessions"],1)
        self.assertEqual(metrics["cache_rate"],0.5)
        self.assertEqual(metrics["tool_success_rate"],1.0)
        self.assertEqual(metrics["original_per_attempt"],1.0)
        self.assertIsNone(metrics["confirmed_claim_rate"])
        self.assertIsNone(metrics["business_yield"])
        loop.run(r)
        model.assert_called() # terminal replay must not add an inference
        self.assertEqual(model.call_count,3)

    def test_incomplete_and_unknown_receipt_remain_distinct(self):
        from agent_contracts import Status
        r,_,result,model,_=self.run_case(task_id="TASK-UNKNOWN",timeout=True)
        row=self.store.detail("usr_alex",r.logical_request_id,admin=True)
        self.assertEqual(result.status,Status.RESULT_UNCERTAIN)
        self.assertEqual(row["status"],"result_uncertain")
        self.assertEqual(row["summary"]["model_receipts_uncertain"],1)
        self.assertEqual(row["summary"]["model_receipts_received"],0)
        self.assertFalse(row["summary"]["provider_token_usage_complete"])
        model.assert_called_once()
        r,_,result,model,_=self.run_case(task_id="TASK-RECOVER",crash=True)
        self.assertEqual(result.status,Status.COMPLETED,result.error_code)
        row=self.store.detail("usr_alex",r.logical_request_id,admin=True)
        self.assertEqual(row["summary"]["model_receipts_received"],3)
        self.assertTrue(any(e.get("execution_source")=="receipt_reuse" for e in row["trace"]))
        self.assertEqual(model.call_count,3)

    def test_admin_pagination_owner_reauth_and_read_only(self):
        r,_,_,_,_=self.run_case(task_id="TASK-1")
        r2,_,_,_,_=self.run_case(task_id="TASK-2")
        row=self.store.detail("usr_alex",r.logical_request_id,admin=True)
        day=row["started_at"][:10]
        day_date=date.fromisoformat(day)
        before={f.name:f.read_bytes() for f in self.store.root.glob("*.json")}
        with patch.object(A,"_today_beijing",return_value=day_date),patch.dict(os.environ,{"CRM_ISOLATED_AGENT_AUDIT_ROOT":str(self.store.root),"CRM_TEST_MODE":"1"}):
            a=A.list_entries(self.db,"usr_alex",day=day,source="agent_runtime",limit=1)
            b=A.list_entries(self.db,"usr_alex",day=day,source="agent_runtime",limit=1,offset=1)
            self.assertEqual(a["total"],2)
            self.assertEqual({a["items"][0]["id"],b["items"][0]["id"]},{r.logical_request_id,r2.logical_request_id})
            self.assertTrue(A.entry_detail(self.db,"usr_alex","agent_runtime",r.logical_request_id)["read_only"])
            with self.assertRaises(PermissionError):
                A.entry_detail(self.db,"usr_iris","agent_runtime",r.logical_request_id)
            with self.assertRaises(LookupError):
                self.store.detail("usr_iris",r.logical_request_id,authorize=lambda *a:True)
            with self.assertRaises(LookupError):
                self.store.detail(r.owner_user_id,r.logical_request_id,authorize=lambda *a:False)
        self.assertEqual(before,{f.name:f.read_bytes() for f in self.store.root.glob("*.json")})
        self.assertEqual(self.db.total_changes,0)

    def test_retention_tamper_and_publish_failure(self):
        from datetime import timedelta
        from agent_contracts import Status
        r,loop,result,model,_=self.run_case()
        with self.assertRaises(LookupError):
            self.store.detail("usr_alex",r.logical_request_id,admin=True,now=datetime.now(timezone.utc)+timedelta(days=8))
        path=self.store.root/(r.logical_request_id+".json")
        path.chmod(0o644)
        with self.assertRaises(LookupError):self.store.detail("usr_alex",r.logical_request_id,admin=True)
        path.chmod(0o600)
        data=json.loads(path.read_text())
        data["row"]["status"]="tampered"
        path.write_text(json.dumps(data))
        with self.assertRaises(LookupError):self.store.detail("usr_alex",r.logical_request_id,admin=True)
        broken=Mock()
        broken.publish.side_effect=OSError("synthetic disk error")
        r,loop,result,model,_=self.run_case(task_id="TASK-LOG-FAIL",store=broken)
        self.assertEqual(result.status,Status.COMPLETED,result.error_code)
        self.assertTrue(result.usage["audit_publication_failed"])
        loop.run(r)
        self.assertEqual(model.call_count,3)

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
