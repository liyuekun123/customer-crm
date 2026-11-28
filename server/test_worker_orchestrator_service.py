import os
import json
import tempfile
import unittest
from unittest.mock import patch

import db
import task_work_sync as TASK_SYNC
import whatsapp_history_sync as WHS
import worker_orchestrator_service as O
import services as SV


class WorkerOrchestratorTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="orc-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = self.path
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-O1','Orchestrator Test','跟进中',?,?)""",
            (now, now),
        )
        self.conn.commit()
        self.original_steps = dict(O._STEP_FUNCS)

    def tearDown(self):
        O._STEP_FUNCS.clear()
        O._STEP_FUNCS.update(self.original_steps)
        self.conn.close()
        db.DB_PATH = self.old_db_path
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_connection_failure_does_not_leak_run_lock(self):
        import sqlite3
        with patch.object(O,"get_conn",side_effect=sqlite3.OperationalError("synthetic")):
            with self.assertRaises(sqlite3.OperationalError):
                O.run_once(limit=1,requested_by="test")
        self.assertTrue(O._RUN_LOCK.acquire(blocking=False))
        O._RUN_LOCK.release()

    def test_large_snapshot_persisted_and_detail_api_lossless(self):
        rid,_=O._create_run(self.conn,limit=1,requested_by="test")
        name="recalculate_today"
        sid=O._step_start(self.conn,rid,1,name)
        result={"ok":True,"today":{"rows":["synthetic"*1000]*20}}
        O._step_finish(self.conn,sid,status_value="completed",duration_ms=1,result=result)
        raw=self.conn.execute("SELECT result_json FROM worker_orchestrator_steps WHERE id=?",(sid,)).fetchone()[0]
        self.assertEqual(json.loads(raw)["_step_storage_format"],O.LOG_CODEC.STEP_FORMAT)
        payload={"ok":True,"steps":[{"index":1,"name":name,"result":result}]}
        compact=O.LOG_CODEC.encode(self.conn,rid,payload)
        self.conn.execute("UPDATE worker_orchestrator_runs SET status='completed',result_json=? WHERE id=?",(compact,rid))
        self.conn.commit()
        row=O.recent_runs(limit=1)["items"][0]
        self.assertEqual(json.loads(row["result_json"]),payload)
        self.assertEqual(json.loads(row["steps"][0]["result_json"]),result)
        summary=O.recent_runs(limit=1,include_details=False)["items"][0]
        self.assertNotIn("result_json",summary)

    def test_preview_is_read_only_and_background_remains_disabled(self):
        before_runs = self.conn.execute(
            "SELECT COUNT(*) FROM worker_orchestrator_runs"
        ).fetchone()[0]
        before_steps = self.conn.execute(
            "SELECT COUNT(*) FROM worker_orchestrator_steps"
        ).fetchone()[0]

        out = O.preview(limit=5)

        self.assertTrue(out["ok"])
        self.assertTrue(out["read_only"])
        self.assertFalse(out["network_calls"])
        self.assertEqual(
            [x["name"] for x in out["steps"]],
            list(O.STEP_ORDER),
        )
        self.assertEqual(out["summary"]["would_execute"], 0)
        self.assertEqual(out["summary"]["would_approve"], 0)
        self.assertEqual(out["summary"]["would_schedule"], 0)
        self.assertEqual(out["summary"]["would_send"], 0)
        self.assertEqual(
            out["approval_budget"]["caps"],
            {"total": 15, "email": 10, "whatsapp": 8},
        )
        self.assertEqual(out["approval_budget"]["counts"]["total"], 0)
        self.assertEqual(O.status()["approval_budget"]["counts"]["total"], 0)
        self.assertFalse(O.status()["background_enabled"])
        self.assertTrue(O.status()["scheduler_wired"])
        self.assertFalse(O.status()["background_running"])

        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM worker_orchestrator_runs"
            ).fetchone()[0],
            before_runs,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM worker_orchestrator_steps"
            ).fetchone()[0],
            before_steps,
        )

    def test_execute_runs_all_steps_in_exact_order_with_checkpoints(self):
        calls = []

        def fake(name):
            def _run(limit):
                calls.append((name, limit))
                return {"ok": True, "name": name}
            return _run

        O._STEP_FUNCS.clear()
        O._STEP_FUNCS.update({name: fake(name) for name in O.STEP_ORDER})

        out = O.run_once(limit=3, requested_by="test")

        self.assertTrue(out["ok"])
        self.assertEqual(
            [x[0] for x in calls],
            list(O.STEP_ORDER),
        )
        self.assertEqual(out["completed_steps"], len(O.STEP_ORDER))
        self.assertFalse(out["approved"])
        self.assertFalse(out["scheduled"])
        self.assertFalse(out["sent"])

        run = self.conn.execute(
            "SELECT * FROM worker_orchestrator_runs WHERE id=?",
            (out["run_id"],),
        ).fetchone()
        self.assertEqual(run["status"], "completed")
        self.assertEqual(run["completed_steps"], len(O.STEP_ORDER))
        rows = self.conn.execute(
            """SELECT * FROM worker_orchestrator_steps
               WHERE run_id=? ORDER BY step_index""",
            (out["run_id"],),
        ).fetchall()
        self.assertEqual(len(rows), len(O.STEP_ORDER))
        self.assertTrue(all(r["status"] == "completed" for r in rows))

    def test_release_drain_finishes_current_checkpoint_and_skips_new_steps(self):
        calls=[]
        def run_step(limit):
            calls.append(limit)
            return {"ok":True}
        O._STEP_FUNCS.update({name:run_step for name in O.STEP_ORDER})
        with patch("release_drain.holding",side_effect=lambda service:bool(calls)):
            out=O.run_once(limit=3,requested_by="test")
        self.assertTrue(out["release_drained"])
        self.assertEqual(out["completed_steps"],1)
        self.assertEqual(calls,[3])
        statuses=[r[0] for r in self.conn.execute(
            "SELECT status FROM worker_orchestrator_steps WHERE run_id=? ORDER BY step_index",
            (out["run_id"],))]
        self.assertEqual(statuses,["completed"]+["skipped"]*(len(O.STEP_ORDER)-1))

    def test_step_audit_scope_stamps_automatic_change_with_run_and_evidence(self):
        def write_change(_limit):
            conn = db.get_conn()
            try:
                SV.log_change(
                    conn,
                    "customers",
                    "CUS-O1",
                    "status",
                    "跟进中",
                    "暂停",
                    reason="test deterministic automatic change",
                    actor="task_worker",
                )
                conn.commit()
            finally:
                conn.close()
            return {"ok": True}

        O._STEP_FUNCS.clear()
        O._STEP_FUNCS.update({
            "inbound_sync": write_change,
            **{
                name: (lambda limit, n=name: {"ok": True, "name": n})
                for name in O.STEP_ORDER[1:]
            },
        })

        out = O.run_once(limit=2, requested_by="test")
        self.assertTrue(out["ok"])
        row = self.conn.execute(
            """SELECT * FROM change_log
               WHERE entity='customers' AND entity_id='CUS-O1'
               ORDER BY id DESC LIMIT 1"""
        ).fetchone()
        self.assertEqual(row["worker_run_id"], out["run_id"])
        evidence = json.loads(row["evidence_json"])
        self.assertEqual(evidence["orchestrator_step"], "inbound_sync")
        self.assertEqual(evidence["orchestrator_step_index"], 1)

    def test_failed_early_step_stops_all_later_workers_fail_closed(self):
        calls = []

        def first(limit):
            calls.append("inbound_sync")
            return {"ok": True}

        def second(limit):
            calls.append("bounce_sync")
            return {"ok": False, "error": "mailbox unavailable"}

        def forbidden(name):
            def _run(limit):
                calls.append(name)
                raise AssertionError("later step must not run")
            return _run

        O._STEP_FUNCS.clear()
        O._STEP_FUNCS.update({
            "inbound_sync": first,
            "bounce_sync": second,
            **{
                name: forbidden(name)
                for name in O.STEP_ORDER[2:]
            },
        })

        out = O.run_once(limit=2, requested_by="test")

        self.assertFalse(out["ok"])
        self.assertEqual(out["stopped_after"], "bounce_sync")
        self.assertEqual(calls, ["inbound_sync", "bounce_sync"])
        rows = [
            dict(r) for r in self.conn.execute(
                """SELECT * FROM worker_orchestrator_steps
                   WHERE run_id=? ORDER BY step_index""",
                (out["run_id"],),
            )
        ]
        self.assertEqual(rows[0]["status"], "completed")
        self.assertEqual(rows[1]["status"], "failed")
        self.assertTrue(all(x["status"] == "skipped" for x in rows[2:]))
        run = self.conn.execute(
            "SELECT * FROM worker_orchestrator_runs WHERE id=?",
            (out["run_id"],),
        ).fetchone()
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["stopped_after"], "bounce_sync")
        notice = self.conn.execute(
            """SELECT * FROM crm_notifications
               WHERE dedupe_key='orchestrator-step-fatal:bounce_sync'"""
        ).fetchone()
        self.assertIsNotNone(notice)
        self.assertEqual(notice["kind"], "orchestrator_step_fatal")
        self.assertEqual(notice["severity"], "error")
        self.assertEqual(notice["is_resolved"], 0)

    def test_background_inbound_failure_isolates_only_intake_evidence(self):
        calls=[]
        def stop(_limit):
            calls.append("inbound")
            return {"ok":False,"error":"signed inbox safety check failed"}
        O._STEP_FUNCS.clear()
        O._STEP_FUNCS.update({name:(lambda _limit,n=name: calls.append(n)
            or {"ok":True}) for name in O.STEP_ORDER})
        O._STEP_FUNCS["inbound_sync"]=stop
        with patch.dict(os.environ,{"CRM_LANJING_PROACTIVE_WORKERS_READY":"1"}), \
             patch.object(O.RUNTIME_CONTROL,"automation_enabled",
                          return_value=True), \
             patch.object(O.SCOPE,"active_company",return_value="LANJING"), \
             patch.object(O.LANJING_INTAKE_RESEARCH,"run_batch",
                          return_value={"ok":True,"researched":1,
                                        "sent":False,"outbound_created":False}) as research, \
             patch.object(O.LANJING_INTAKE_TRIAL,"run_batch",
                          side_effect=AssertionError("trial forbidden")), \
             patch.object(O.LANJING_EMPLOYEE_MAILBOX,"run_once",
                          side_effect=AssertionError("mailboxes forbidden")):
            output=O.run_once(limit=3,requested_by="orchestrator_background")
        self.assertFalse(output["ok"])
        self.assertEqual(output["stopped_after"],"inbound_sync")
        self.assertEqual(calls,["inbound"])
        research.assert_called_once_with(limit=2)
        statuses={r["step_name"]:r["status"] for r in self.conn.execute(
            "SELECT step_name,status FROM worker_orchestrator_steps "
            "WHERE run_id=?",(output["run_id"],))}
        self.assertEqual(statuses["inbound_sync"],"failed")
        self.assertEqual(statuses["intake_research"],"completed")
        self.assertEqual(statuses["general_task_worker"],"skipped")
        self.assertEqual(statuses["prospect_worker"],"skipped")
        self.assertFalse(output["sent"])
        self.assertFalse(output["approved"])

    def test_account_failure_runs_only_healthy_reviewed_first_touch(self):
        from contextlib import ExitStack
        import mailbox_health_scope as MHS
        import multi_sales_inbound_worker as INBOUND
        import multi_sales_email_policy as PERSONAL
        import release_drain as DRAIN
        calls=[]
        O._STEP_FUNCS.clear()
        O._STEP_FUNCS.update({name:(lambda _limit,n=name: calls.append(n) or {"ok":True}) for name in O.STEP_ORDER})
        O._STEP_FUNCS["inbound_sync"]=lambda _ : {"ok":False,"error":"unified signed inbox worker not healthy"}
        env={"CRM_LANJING_PROACTIVE_WORKERS_READY":"1",
             "LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED":"1",
             "LANJING_4193_STEP4_INBOUND_TRANSPORT_ENABLED":"1",
             "EMAIL_MCP_HTTP_URL":MHS.HUB_ENDPOINT,
             "CRM_PROSPECT_AI_RESEARCH_V2_FIRST_TOUCH_DRAFTS":"1",
             "CRM_MAILBOX_ISOLATION_FIRST_TOUCH_ENABLED":"1"}
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ,env))
            for obj,key,val in ((O.RUNTIME_CONTROL,"automation_enabled",True),(O.SCOPE,"active_company","LANJING"),
                (DRAIN,"holding",False),(INBOUND,"enabled",True),(INBOUND,"selected_streams",("replies","bounces")),
                (INBOUND,"native_account_allowlist",frozenset(("mail_a","mail_b"))),
                (PERSONAL,"native_employee_drafts_enabled",True),(PERSONAL,"legacy_alex_retired",True),
                (O.PROSPECT_RESEARCH_V2,"_enabled",True),(O.LANJING_INTAKE_RESEARCH,"run_batch",{"ok":True}),
                (MHS,"live_hub_health",{})):
                stack.enter_context(patch.object(obj,key,return_value=val))
            decision=stack.enter_context(patch.object(MHS,"plan",return_value={"global_ready":True,
                "eligible":{"mail_b":"usr_iris"},"blocked":{"mail_a":"signed_inbound_not_healthy"}}))
            preview=stack.enter_context(patch.object(O.PROSPECT_DRAFT_V2,"preview",return_value={"eligible":1}))
            draft=stack.enter_context(patch.object(O.PROSPECT_DRAFT_V2,"run_batch",return_value={"processed":1,"approved":False,"sent":False}))
            output=O.run_once(limit=2,requested_by="orchestrator_background")
            self.assertFalse(output["ok"])
            self.assertEqual(output["stopped_after"],"inbound_sync")
            self.assertEqual(calls,[])
            preview.assert_called_once()
            self.assertEqual(preview.call_args.kwargs,{"owner_user_id":"usr_iris","limit":1})
            self.assertEqual(draft.call_args.kwargs["owner_user_id"],"usr_iris")
            self.assertEqual(draft.call_args.kwargs["mailbox_scope"].account,"mail_b")
            statuses={r["step_name"]:r["status"] for r in self.conn.execute(
                "SELECT step_name,status FROM worker_orchestrator_steps WHERE run_id=?",(output["run_id"],))}
            self.assertEqual(statuses["inbound_sync"],"failed")
            self.assertEqual(statuses["prospect_worker"],"completed")
            self.assertEqual(statuses["general_task_worker"],"skipped")
            self.assertEqual(statuses["daily_acquisition"],"skipped")
            self.assertFalse(output["approved"]);self.assertFalse(output["sent"])
            draft.reset_mock();decision.return_value={"global_ready":False,"eligible":{},"blocked":{}}
            output=O.run_once(limit=2,requested_by="orchestrator_background")
            self.assertFalse(output["ok"])
            draft.assert_not_called()
            decision.return_value={"global_ready":True,"eligible":{"mail_b":"usr_iris"},
                                   "blocked":{"mail_a":"signed_inbound_not_healthy"}}
            with patch.dict(os.environ,{"CRM_MAILBOX_ISOLATION_FIRST_TOUCH_ENABLED":"0"}):
                output=O.run_once(limit=2,requested_by="orchestrator_background")
                self.assertFalse(output["ok"])
                draft.assert_not_called()

    def test_manual_failed_cycle_never_triggers_intake_recovery(self):
        O._STEP_FUNCS.clear()
        O._STEP_FUNCS.update({name:(lambda _limit:{"ok":True})
                              for name in O.STEP_ORDER})
        O._STEP_FUNCS["inbound_sync"]=lambda _:{"ok":False,"error":"unhealthy"}
        with patch.dict(os.environ,{"CRM_LANJING_PROACTIVE_WORKERS_READY":"1"}), \
             patch.object(O.LANJING_INTAKE_RESEARCH,"run_batch",
                          side_effect=AssertionError("no live research")) as research:
            output=O.run_once(limit=2,requested_by="web")
        self.assertFalse(output["ok"])
        research.assert_not_called()
        statuses={r["step_name"]:r["status"] for r in self.conn.execute(
            "SELECT step_name,status FROM worker_orchestrator_steps "
            "WHERE run_id=?",(output["run_id"],))}
        self.assertEqual(statuses["intake_research"],"skipped")

    def test_operator_pause_blocks_isolated_intake(self):
        O._STEP_FUNCS.clear()
        O._STEP_FUNCS.update({name:(lambda _limit:{"ok":True})
                              for name in O.STEP_ORDER})
        O._STEP_FUNCS["inbound_sync"]=lambda _:{"ok":False,"error":"unhealthy"}
        with patch.dict(os.environ,{"CRM_LANJING_PROACTIVE_WORKERS_READY":"1"}), \
             patch.object(O.RUNTIME_CONTROL,"automation_enabled",
                          return_value=False), \
             patch.object(O.LANJING_INTAKE_RESEARCH,"run_batch",
                          side_effect=AssertionError("paused")) as research:
            output=O.run_once(limit=2,requested_by="orchestrator_background")
        self.assertFalse(output["ok"])
        research.assert_not_called()

    def test_dependency_paused_step_does_not_stop_unrelated_later_steps(self):
        calls = []

        def fake(name):
            def _run(limit):
                calls.append(name)
                if name == "whatsapp_inbound_sync":
                    return {
                        "ok": True,
                        "degraded": True,
                        "dependency_paused": True,
                        "dependency": "whatsapp_bridge",
                        "operation": "whatsapp_cached_inbound",
                        "error": "WhatsApp scheduler bridge unavailable",
                    }
                return {"ok": True, "name": name}
            return _run

        O._STEP_FUNCS.clear()
        O._STEP_FUNCS.update({name: fake(name) for name in O.STEP_ORDER})
        out = O.run_once(limit=2, requested_by="test")
        self.assertTrue(out["ok"])
        self.assertEqual(calls, list(O.STEP_ORDER))
        step = next(x for x in out["steps"] if x["name"] == "whatsapp_inbound_sync")
        self.assertEqual(step["status"], "completed")
        self.assertTrue(step["result"]["dependency_paused"])
        notice = self.conn.execute(
            """SELECT * FROM crm_notifications
               WHERE dedupe_key='orchestrator-dependency-paused:whatsapp_inbound_sync:whatsapp_bridge'"""
        ).fetchone()
        self.assertIsNotNone(notice)
        self.assertEqual(notice["kind"], "orchestrator_dependency_paused")
        self.assertEqual(notice["is_resolved"], 0)

        O._STEP_FUNCS.clear()
        O._STEP_FUNCS.update({
            name: (lambda limit, n=name: {"ok": True, "name": n})
            for name in O.STEP_ORDER
        })
        recovered = O.run_once(limit=2, requested_by="test")
        self.assertTrue(recovered["ok"])
        notice = self.conn.execute(
            """SELECT * FROM crm_notifications
               WHERE dedupe_key='orchestrator-dependency-paused:whatsapp_inbound_sync:whatsapp_bridge'"""
        ).fetchone()
        self.assertEqual(notice["is_resolved"], 1)

    def test_whatsapp_scheduler_exception_is_converted_to_lane_pause(self):
        old_sync = O.WHATSAPP_RESULT_SYNC.sync_all
        try:
            O.WHATSAPP_RESULT_SYNC.sync_all = lambda: (_ for _ in ()).throw(
                O.WSC.WhatsAppSchedulerError("WhatsApp scheduler bridge unavailable")
            )
            out = O._step_whatsapp_inbound_sync(2)
        finally:
            O.WHATSAPP_RESULT_SYNC.sync_all = old_sync
        self.assertTrue(out["ok"])
        self.assertTrue(out["dependency_paused"])
        self.assertEqual(out["dependency"], "whatsapp_bridge")
        self.assertFalse(out["auto_send"])

    def test_codex_provider_exception_is_lane_scoped_but_generic_exception_is_not(self):
        paused = O._provider_isolated(
            "draft",
            lambda: (_ for _ in ()).throw(RuntimeError("Codex provider timed out")),
        )
        self.assertTrue(paused["dependency_paused"])
        self.assertEqual(paused["dependency"], "ai_provider_or_codex_cli")
        with self.assertRaises(RuntimeError):
            O._provider_isolated(
                "draft",
                lambda: (_ for _ in ()).throw(RuntimeError("sqlite database is locked")),
            )

    def test_orchestrator_fatal_notice_dedupes_and_resolves_after_recovery(self):
        def fail(_limit):
            return {"ok": False, "error": "Email MCP unavailable"}

        O._STEP_FUNCS.clear()
        O._STEP_FUNCS.update({
            "inbound_sync": fail,
            **{
                name: (lambda limit, n=name: {"ok": True, "name": n})
                for name in O.STEP_ORDER[1:]
            },
        })
        first = O.run_once(limit=2, requested_by="test")
        second = O.run_once(limit=2, requested_by="test")
        self.assertFalse(first["ok"])
        self.assertFalse(second["ok"])
        rows = self.conn.execute(
            """SELECT * FROM crm_notifications
               WHERE dedupe_key='orchestrator-step-fatal:inbound_sync'"""
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["occurrence_count"], 2)
        self.assertEqual(rows[0]["is_resolved"], 0)

        O._STEP_FUNCS.clear()
        O._STEP_FUNCS.update({
            name: (lambda limit, n=name: {"ok": True, "name": n})
            for name in O.STEP_ORDER
        })
        recovered = O.run_once(limit=2, requested_by="test")
        self.assertTrue(recovered["ok"])
        notice = self.conn.execute(
            """SELECT * FROM crm_notifications
               WHERE dedupe_key='orchestrator-step-fatal:inbound_sync'"""
        ).fetchone()
        self.assertEqual(notice["is_resolved"], 1)
        self.assertIsNotNone(notice["resolved_at"])

    def test_exception_also_stops_later_steps(self):
        calls = []

        def fail(limit):
            calls.append("inbound_sync")
            raise RuntimeError("transport down")

        O._STEP_FUNCS.clear()
        O._STEP_FUNCS.update({
            "inbound_sync": fail,
            **{
                name: (lambda limit, n=name: calls.append(n) or {"ok": True})
                for name in O.STEP_ORDER[1:]
            },
        })
        out = O.run_once(limit=2, requested_by="test")
        self.assertFalse(out["ok"])
        self.assertEqual(out["stopped_after"], "inbound_sync")
        self.assertEqual(calls, ["inbound_sync"])

    def test_general_task_public_adapter_supports_only_configured_safe_mode(self):
        original = TASK_SYNC.TWS.process_batch
        original_mode = TASK_SYNC.BACKGROUND_MODE
        captured = {}

        def fake(limit, *, mode):
            captured["limit"] = limit
            captured["mode"] = mode
            return {"ok": True, "selected": 0, "run_id": "RUN-SAFE"}

        TASK_SYNC.TWS.process_batch = fake
        TASK_SYNC.BACKGROUND_MODE = "safe_write"
        try:
            out = TASK_SYNC.run_once()
        finally:
            TASK_SYNC.BACKGROUND_MODE = original_mode
            TASK_SYNC.TWS.process_batch = original
        self.assertEqual(captured["mode"], "safe_write")
        self.assertEqual(out["run_id"], "RUN-SAFE")

    def test_general_task_worker_safe_write_then_existing_customer_draft_pass(self):
        calls = []
        old_mode = O.TASK_WORK_SYNC.BACKGROUND_MODE
        old_run_once = O.TASK_WORK_SYNC.run_once
        old_process = O.TWS.process_batch
        old_reconcile = O.CLS.reconcile_all
        old_snapshot = O.ABS.snapshot
        try:
            O.TASK_WORK_SYNC.BACKGROUND_MODE = "safe_write"
            O.TASK_WORK_SYNC.run_once = lambda: (
                calls.append(("safe_write", None))
                or {"ok": True, "mode": "safe_write", "selected": 2, "summary": {}}
            )
            O.CLS.reconcile_all = lambda conn, actor=None: {"changed_count": 0}
            O.ABS.snapshot = lambda conn: {
                "counts": {"total": 0, "email": 0, "whatsapp": 0},
                "remaining": {"total": 15, "email": 10, "whatsapp": 8},
                "caps": {"total": 15, "email": 10, "whatsapp": 8},
            }
            def fake_process(limit, *, mode, draft_scope="all"):
                calls.append((mode, draft_scope, limit))
                return {
                    "ok": True,
                    "mode": mode,
                    "selected": 3,
                    "summary": {
                        "drafts_prepared": 3,
                        "draft_candidates": 6,
                        "would_approve": 0,
                        "would_schedule": 0,
                        "would_send": 0,
                    },
                }
            O.TWS.process_batch = fake_process

            # Production uses CRM_MULTI_USER_AUTH=0. The independent V2
            # research lane must still be reached from this shared branch.
            with patch.dict(os.environ, {"CRM_MULTI_USER_AUTH": "0"}), patch.object(
                O, "_run_owner_scoped_prospect_v2",
                return_value=(
                    {"enabled": True, "processed": 1, "sent": False},
                    {"enabled": True, "processed": 0, "sent": False},
                ),
            ) as v2_dispatch:
                out = O._step_general_task_worker(5)
        finally:
            O.TASK_WORK_SYNC.BACKGROUND_MODE = old_mode
            O.TASK_WORK_SYNC.run_once = old_run_once
            O.TWS.process_batch = old_process
            O.CLS.reconcile_all = old_reconcile
            O.ABS.snapshot = old_snapshot

        self.assertEqual(calls[0], ("safe_write", None))
        self.assertEqual(calls[1], ("draft", "existing_customer", 5))
        self.assertEqual(out["draft_result"]["summary"]["drafts_prepared"], 3)
        self.assertTrue(out["creates_external_drafts"])
        self.assertFalse(out["approves_external_send"])
        self.assertFalse(out["schedules_external_send"])
        self.assertFalse(out["sends_external_message"])
        v2_dispatch.assert_called_once_with()
        self.assertTrue(out["owner_scoped_prospect_research_v2"]["enabled"])
        self.assertEqual(out["owner_scoped_prospect_research_v2"]["processed"], 1)
        self.assertFalse(out["owner_scoped_prospect_research_v2"]["sent"])

    def test_owner_scoped_canary_does_not_run_when_disabled(self):
        with patch.object(O.SCOPE, "active_company", return_value="LANJING"), \
             patch.object(O.PROSPECT_RESEARCH_V2, "_enabled", return_value=False), \
             patch.object(O.PROSPECT_RESEARCH_V2, "run_batch") as forbidden:
            company, contacts = O._run_owner_scoped_prospect_v2()
        self.assertFalse(company["enabled"])
        self.assertFalse(contacts["enabled"])
        forbidden.assert_not_called()

    def test_owner_scoped_canary_runs_under_current_auth_mode(self):
        # A fake worker proves dispatch only. Never search a live prospect.
        with patch.dict(os.environ, {"CRM_MULTI_USER_AUTH": "0"}), \
             patch.object(O.SCOPE, "active_company", return_value="LANJING"), \
             patch.object(O.PROSPECT_RESEARCH_V2, "_enabled", return_value=True), \
             patch.object(O.PROSPECT_RESEARCH_V2, "quarantine_stale_running", return_value=0), \
             patch.object(O.PROSPECT_CONTACT_V2, "quarantine_stale_running", return_value=0), \
             patch.object(O.PROSPECT_RESEARCH_V2, "eligible_owners", return_value=["usr_alex"]), \
             patch.object(O.PROSPECT_RESEARCH_V2, "run_batch", return_value={
                 "processed": 1, "sent": False, "approved": False,
             }) as run:
            company, contacts = O._run_owner_scoped_prospect_v2()
        run.assert_called_once_with(limit=1, owner_user_id="usr_alex")
        self.assertTrue(company["enabled"])
        self.assertEqual(company["owner_lanes"], 1)
        self.assertEqual(company["processed"], 1)
        self.assertEqual(contacts["processed"], 0)
        self.assertFalse(company["sent"])

    def test_known_wa_sync_scope_does_not_enumerate_plain_contact_numbers(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,whatsapp,is_do_not_send
               ) VALUES('CON-PLAIN','CUS-O1','Plain Contact','+15550000001',0)"""
        )
        self.conn.execute(
            """INSERT INTO whatsapp_outbox(
                 id,customer_id,contact_id,recipient_name,phone_e164,message,
                 send_at_beijing,status,approval_status,content_hash,
                 created_at,updated_at
               ) VALUES(
                 'WA-KNOWN','CUS-O1','CON-PLAIN','Plain Contact',
                 '+15550000002','hello',?,'sent','approved','hash-known',?,?
               )""",
            (now, now, now),
        )
        self.conn.execute(
            """INSERT INTO whatsapp_inbound(
                 id,phone_e164,message_key,direction,match_status,created_at,updated_at
               ) VALUES(
                 'WAI-KNOWN','15550000003','m1','inbound','unmatched',?,?
               )""",
            (now, now),
        )
        self.conn.commit()
        phones = WHS.known_inbound_phones(self.conn, limit=20)
        self.assertIn("+15550000002", phones)
        self.assertIn("15550000003", phones)
        self.assertNotIn("+15550000001", phones)

    def test_whatsapp_step_reconciles_pending_lookup_before_cached_inbound(self):
        calls = []
        original_transport = O.WHATSAPP_RESULT_SYNC.sync_all
        original_pending = O.PWL.sync_pending
        original_inbound = O.WHS.sync_known_inbound

        O.WHATSAPP_RESULT_SYNC.sync_all = lambda: calls.append("transport") or {"ok": True}
        O.PWL.sync_pending = lambda limit=30: calls.append("pending_lookup") or {"ok": True, "checked": 0}
        O.WHS.sync_known_inbound = lambda **kwargs: calls.append("cached_inbound") or {"ok": True, "checked": 0}
        try:
            out = O._step_whatsapp_inbound_sync(2)
        finally:
            O.WHATSAPP_RESULT_SYNC.sync_all = original_transport
            O.PWL.sync_pending = original_pending
            O.WHS.sync_known_inbound = original_inbound

        self.assertTrue(out["ok"])
        self.assertEqual(calls, ["transport", "pending_lookup", "cached_inbound"])
        self.assertFalse(out["starts_history_jobs"])

    def test_daily_acquisition_step_reconciles_supply_alerts_without_new_worker(self):
        old_run=O.DAILY_ACQ.run_once
        old_alerts=O.SUPPLY_ALERTS.reconcile
        calls={"alerts":0}
        try:
            O.DAILY_ACQ.run_once=lambda **kwargs:{
                "ok":True,
                "action":"no_op",
                "safety":{"auto_approve":False,"auto_schedule":False,"auto_send":False},
            }
            O.SUPPLY_ALERTS.reconcile=lambda conn,**kwargs:(
                calls.__setitem__("alerts",calls["alerts"]+1)
                or {
                    "version":"acquisition-supply-alerts-v1",
                    "phase":"SLO-05",
                    "counts":{"P1":0,"P2":1,"requires_human":0,"iphone_push":0},
                    "auto_recovery":{
                        "new_worker_created":False,
                        "new_discovery_run_created":False,
                    },
                    "history":{"version":"acquisition-supply-history-v1","phase":"SLO-06"},
                }
            )
            out=O._step_daily_acquisition(2)
        finally:
            O.DAILY_ACQ.run_once=old_run
            O.SUPPLY_ALERTS.reconcile=old_alerts
        self.assertTrue(out["ok"])
        self.assertEqual(calls["alerts"],1)
        self.assertEqual(out["supply_alerts"]["phase"],"SLO-05")
        self.assertEqual(out["supply_history"]["phase"],"SLO-06")
        self.assertFalse(out["supply_alerts"]["auto_recovery"]["new_worker_created"])
        self.assertFalse(out["safety"]["auto_send"])

    def test_fastapi_cutover_suppresses_overlapping_legacy_workers(self):
        import app as APP

        calls = []
        originals = []
        old_enabled = APP.ORCHESTRATOR.BACKGROUND_ENABLED

        def patch_start(module, name):
            originals.append((module, "start", module.start))
            module.start = lambda n=name: calls.append(n)

        try:
            APP.ORCHESTRATOR.BACKGROUND_ENABLED = True
            originals.append((APP.ORCHESTRATOR, "start", APP.ORCHESTRATOR.start))
            APP.ORCHESTRATOR.start = lambda: calls.append("worker_orchestrator") or {"started": True}

            overlapping = (
                ("email_result_sync", APP.EMAIL_SYNC),
                ("email_bounce_sync", APP.EMAIL_BOUNCE_SYNC),
                ("email_reply_sync", APP.EMAIL_REPLY_SYNC),
                ("whatsapp_result_sync", APP.WHATSAPP_RESULT_SYNC),
                ("attention_task_sync", APP.ATTENTION_TASK_SYNC),
                ("p1_auto_verification", APP.P1_AUTO_VERIFY),
                ("notification_recovery", APP.NOTIFICATION_RECOVERY),
                ("prospect_agent_sync", APP.AGENT_WORK_SYNC),
                ("general_task_sync", APP.TASK_WORK_SYNC),
            )
            nonoverlap = (
                ("email_ai_sync", APP.EMAIL_AI_SYNC),
                ("email_followup_sync", APP.EMAIL_FOLLOWUP_SYNC),
                ("agent_work_watchdog", APP.AGENT_WORK_WATCHDOG),
                ("orchestrator_supervisor", APP.ORCHESTRATOR_SUPERVISOR),
                ("prospect_discovery_worker", APP.DISCOVERY_WORKER),
            )
            for name, module in overlapping + nonoverlap:
                patch_start(module, name)

            out = APP._start_background_workers()
            self.assertEqual(out["mode"], "orchestrator")
            self.assertIn("worker_orchestrator", calls)
            self.assertIn("email_result_sync", calls)
            self.assertEqual(
                set(out["suppressed"]),
                {name for name, _ in overlapping},
            )
            for name, _ in overlapping:
                if name != "email_result_sync":
                    self.assertNotIn(name, calls)
            for name, _ in nonoverlap:
                self.assertIn(name, calls)
        finally:
            APP.ORCHESTRATOR.BACKGROUND_ENABLED = old_enabled
            for module, attr, value in reversed(originals):
                setattr(module, attr, value)

    def test_priority_provider_retry_runs_before_due_gate(self):
        original_queue = O.AWS.queue_snapshot
        original_process = O.AWS.process_batch
        original_gate = O.TGRS.preview
        calls = []
        try:
            O.AWS.queue_snapshot = lambda limit=500: {
                "counts": {"provider_retry": 2, "approval": 0, "contacts": 0, "deep_research": 4}
            }
            O.AWS.process_batch = lambda limit, **kw: calls.append(("provider", limit)) or {
                "run_id": "AWR-P1",
                "summary": {"selected": limit, "errors": 0},
                "results": [],
            }
            O.TGRS.preview = lambda **kwargs: (_ for _ in ()).throw(
                AssertionError("Gate preview should not preempt P1 provider retry")
            )
            with patch("outreach_conversion_recovery.provider_candidates",return_value=[{"task_id":str(i)} for i in range(2)]):
                out = O._step_prospect_worker(5)
        finally:
            O.AWS.queue_snapshot = original_queue
            O.AWS.process_batch = original_process
            O.TGRS.preview = original_gate

        self.assertTrue(out["ok"])
        self.assertEqual(out["action"], "provider_retry_priority")
        self.assertEqual(out["priority_lane"], "P1")
        self.assertEqual(calls, [("provider", 2)])

    def test_priority_provider_retry_uses_unified_total_remaining_slots(self):
        now = db.now_str()
        for i in range(7):
            self.conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,to_addr,subject,body_text,status,approval_status,
                     content_hash,created_at,updated_at
                   ) VALUES(?,?,?,?,?,'awaiting_approval','awaiting_approval',?,?,?)""",
                (
                    f"EML-ORC-CAP-{i}", "CUS-O1", f"cap{i}@example.com",
                    "cap", "body", f"eh-{i}", now, now,
                ),
            )
            self.conn.execute(
                """INSERT INTO whatsapp_outbox(
                     id,customer_id,recipient_name,phone_e164,message,send_at_beijing,
                     mode,status,approval_status,content_hash,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,'auto_send','awaiting_approval','awaiting_approval',?,?,?)""",
                (
                    f"WAO-ORC-CAP-{i}", "CUS-O1", "Buyer", f"+15551230{i:03d}",
                    "hello", "2099-01-01 10:00", f"wh-{i}", now, now,
                ),
            )
        self.conn.commit()

        original_queue = O.AWS.queue_snapshot
        original_process = O.AWS.process_batch
        original_gate = O.TGRS.preview
        calls = []
        try:
            O.AWS.queue_snapshot = lambda limit=500: {
                "counts": {"provider_retry": 3, "approval": 0, "contacts": 0, "deep_research": 0}
            }
            O.AWS.process_batch = lambda limit, **kw: calls.append(("provider", limit)) or {
                "run_id": "AWR-CAP",
                "summary": {"selected": limit, "errors": 0},
                "results": [],
            }
            O.TGRS.preview = lambda **kwargs: {"count": 0, "items": []}
            with patch("outreach_conversion_recovery.provider_candidates",return_value=[{"task_id":str(i)} for i in range(3)]):
                out = O._step_prospect_worker(5)
        finally:
            O.AWS.queue_snapshot = original_queue
            O.AWS.process_batch = original_process
            O.TGRS.preview = original_gate

        self.assertEqual(calls, [("provider", 1)])
        self.assertEqual(out["approval_count"], 14)
        self.assertEqual(out["approval_cap"], 15)
        self.assertEqual(out["approval_budget"]["remaining"]["total"], 1)

    def test_priority_due_existing_customer_gate_defers_new_prospect(self):
        original_queue = O.AWS.queue_snapshot
        original_gate = O.TGRS.preview
        original_agent = O.AGENT_WORK_SYNC.run_once
        called = {"agent": 0}
        try:
            O.AWS.queue_snapshot = lambda limit=500: {
                "counts": {"provider_retry": 0, "approval": 0, "contacts": 3, "deep_research": 6}
            }
            O.TGRS.preview = lambda **kwargs: {"count": 2, "items": [{"task_id":"G1","gate_type":"no_contact","can_execute_now":True},{"task_id":"G2","gate_type":"no_valid_email","can_execute_now":True}]}
            O.AGENT_WORK_SYNC.run_once = lambda: (
                called.__setitem__("agent", called["agent"] + 1)
                or {"ok": True}
            )
            out = O._step_prospect_worker(5)
        finally:
            O.AWS.queue_snapshot = original_queue
            O.TGRS.preview = original_gate
            O.AGENT_WORK_SYNC.run_once = original_agent

        self.assertTrue(out["ok"])
        self.assertEqual(out["action"], "deferred_for_existing_customer_gate")
        self.assertEqual(out["priority_lane"], "P2")
        self.assertEqual(out["due_gate_count"], 2)
        self.assertEqual(called["agent"], 0)

    def test_priority_prospect_runs_when_no_higher_automatic_work(self):
        original_queue = O.AWS.queue_snapshot
        original_gate = O.TGRS.preview
        original_agent = O.AGENT_WORK_SYNC.run_once
        try:
            O.AWS.queue_snapshot = lambda limit=500: {
                "counts": {"provider_retry": 0, "approval": 0, "contacts": 0, "deep_research": 4}
            }
            O.TGRS.preview = lambda **kwargs: {"count": 0, "items": []}
            O.AGENT_WORK_SYNC.run_once = lambda: {
                "ok": True,
                "action": "research_only",
                "selected": 2,
            }
            out = O._step_prospect_worker(5)
        finally:
            O.AWS.queue_snapshot = original_queue
            O.TGRS.preview = original_gate
            O.AGENT_WORK_SYNC.run_once = original_agent

        self.assertTrue(out["ok"])
        self.assertEqual(out["action"], "deferred_new_prospect_to_daily_acquisition")
        self.assertEqual(out["priority_lane"], "P3")
        self.assertIn("DA-03/05 owns cold Prospect", out["reason"])

    def test_startup_recovery_closes_recent_orphaned_run_immediately(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO worker_orchestrator_runs(
                 id,mode,status,requested_limit,requested_by,started_at,
                 completed_steps,result_json,created_at,updated_at
               ) VALUES(
                 'ORC-ORPHAN','execute','running',5,'orchestrator_background',?,
                 4,'{}',?,?
               )""",
            (now, now, now),
        )
        self.conn.execute(
            """INSERT INTO worker_orchestrator_steps(
                 id,run_id,step_index,step_name,status,started_at,
                 result_json,created_at,updated_at
               ) VALUES(
                 'ORC-ORPHAN:05','ORC-ORPHAN',5,'general_task_worker',
                 'running',?,'{}',?,?
               )""",
            (now, now, now),
        )
        self.conn.commit()

        recovered = O.recover_orphaned_runs_on_startup()
        self.assertEqual(recovered, ["ORC-ORPHAN"])
        run = self.conn.execute(
            "SELECT * FROM worker_orchestrator_runs WHERE id='ORC-ORPHAN'"
        ).fetchone()
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["stopped_after"], "process_restart_recovery")
        step = self.conn.execute(
            "SELECT * FROM worker_orchestrator_steps WHERE id='ORC-ORPHAN:05'"
        ).fetchone()
        self.assertEqual(step["status"], "failed")
        self.assertIn("previous process stopped", step["error"])

    def test_database_guard_rejects_recent_running_run(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO worker_orchestrator_runs(
                 id,mode,status,requested_limit,requested_by,started_at,
                 completed_steps,result_json,created_at,updated_at
               ) VALUES(
                 'ORC-ACTIVE','execute','running',5,'test',?,
                 0,'{}',?,?
               )""",
            (now, now, now),
        )
        self.conn.commit()

        out = O.run_once(limit=2, requested_by="test")
        self.assertFalse(out["ok"])
        self.assertTrue(out["busy"])
        self.assertIn("already active", out["error"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM worker_orchestrator_runs"
            ).fetchone()[0],
            1,
        )

    def test_stale_running_run_is_failed_before_new_cycle(self):
        old = "2000-01-01 00:00:00"
        self.conn.execute(
            """INSERT INTO worker_orchestrator_runs(
                 id,mode,status,requested_limit,requested_by,started_at,
                 completed_steps,result_json,created_at,updated_at
               ) VALUES(
                 'ORC-STALE','execute','running',5,'test',?,
                 0,'{}',?,?
               )""",
            (old, old, old),
        )
        self.conn.execute(
            """INSERT INTO worker_orchestrator_steps(
                 id,run_id,step_index,step_name,status,started_at,
                 result_json,created_at,updated_at
               ) VALUES(
                 'ORC-STALE:01','ORC-STALE',1,'inbound_sync','running',?,
                 '{}',?,?
               )""",
            (old, old, old),
        )
        self.conn.commit()

        O._STEP_FUNCS.clear()
        O._STEP_FUNCS.update({
            name: (lambda limit, n=name: {"ok": True, "name": n})
            for name in O.STEP_ORDER
        })
        out = O.run_once(limit=2, requested_by="test")
        self.assertTrue(out["ok"])
        self.assertEqual(out["recovered_stale_run_id"], "ORC-STALE")

        stale = self.conn.execute(
            "SELECT * FROM worker_orchestrator_runs WHERE id='ORC-STALE'"
        ).fetchone()
        self.assertEqual(stale["status"], "failed")
        self.assertEqual(stale["stopped_after"], "stale_process_recovery")
        step = self.conn.execute(
            "SELECT * FROM worker_orchestrator_steps WHERE id='ORC-STALE:01'"
        ).fetchone()
        self.assertEqual(step["status"], "failed")

    def test_background_start_is_disabled_by_default(self):
        out = O.start()
        self.assertFalse(out["started"])
        self.assertEqual(out["reason"], "disabled")
        self.assertFalse(O.status()["background_running"])

    def test_status_reports_legacy_worker_conflict_visibility(self):
        out = O.status()
        self.assertIn("legacy_workers", out)
        self.assertIn("database_run_guard", out)
        self.assertTrue(out["database_run_guard"]["enabled"])
        self.assertGreaterEqual(
            out["database_run_guard"]["stale_after_seconds"],
            1800,
        )
        workers = out["legacy_workers"]["workers"]
        self.assertIn("email_reply_sync", workers)
        self.assertIn("email_bounce_sync", workers)
        self.assertIn("general_task_sync", workers)
        self.assertIn("prospect_agent_sync", workers)
        self.assertIn("configured_enabled", out["legacy_workers"])
        self.assertIn("running_workers", out["legacy_workers"])
        self.assertEqual(
            out["legacy_workers"]["conflict_free"],
            not bool(out["legacy_workers"]["must_stop_before_orchestrator_background"]),
        )

    def test_resume_gap_detection_ignores_normal_poll_and_detects_sleep_jump(self):
        expected = 15.0
        self.assertFalse(O._resume_gap_detected(expected, expected + 1.0))
        self.assertTrue(
            O._resume_gap_detected(
                expected,
                expected + O.RESUME_GAP_SECONDS + 1.0,
            )
        )

    def test_resume_readiness_uses_live_imap_probe_and_records_state(self):
        with O._resume_lock:
            old = dict(O._resume_state)
            O._resume_state.update({
                "pending": True,
                "readiness_attempts": 0,
                "last_error": None,
            })
        try:
            with patch.object(
                O.EMC,
                "imap_readiness",
                return_value={"ok": True, "status": "ready", "folder": "INBOX"},
            ) as probe:
                out = O._resume_readiness_once()
            self.assertTrue(out["ok"])
            probe.assert_called_once_with(folder="INBOX")
            snap = O._resume_snapshot()
            self.assertEqual(snap["readiness_attempts"], 1)
            self.assertIsNotNone(snap["last_readiness_at"])
            self.assertIsNone(snap["last_error"])
        finally:
            with O._resume_lock:
                O._resume_state.clear()
                O._resume_state.update(old)

    def test_resume_readiness_keeps_pending_on_transient_email_mcp_error(self):
        with O._resume_lock:
            old = dict(O._resume_state)
            O._resume_state.update({
                "pending": True,
                "readiness_attempts": 0,
                "last_error": None,
            })
        try:
            with patch.object(
                O.EMC,
                "imap_readiness",
                side_effect=O.EMC.EmailMCPError(
                    "Email MCP rejected request: SSL UNEXPECTED_EOF"
                ),
            ):
                out = O._resume_readiness_once()
            self.assertFalse(out["ok"])
            snap = O._resume_snapshot()
            self.assertEqual(snap["readiness_attempts"], 1)
            self.assertIn("UNEXPECTED_EOF", snap["last_error"])
        finally:
            with O._resume_lock:
                O._resume_state.clear()
                O._resume_state.update(old)

    def test_status_exposes_resume_recovery_configuration(self):
        out = O.status()
        resume = out["resume_recovery"]
        self.assertTrue(resume["enabled"])
        self.assertGreater(resume["poll_seconds"], 0)
        self.assertGreater(resume["gap_seconds"], 0)
        self.assertGreaterEqual(resume["grace_seconds"], 0)


    def test_operator_pause_skips_background_active_steps_but_not_manual_run(self):
        calls = []
        def fake(name):
            def _run(limit):
                calls.append(name)
                return {"ok": True, "name": name}
            return _run
        O._STEP_FUNCS.clear()
        O._STEP_FUNCS.update({name: fake(name) for name in O.STEP_ORDER})
        old_enabled = O.RUNTIME_CONTROL.automation_enabled
        try:
            O.RUNTIME_CONTROL.automation_enabled = lambda: False
            background = O.run_once(limit=2, requested_by="orchestrator_background")
            self.assertTrue(background["ok"])
            self.assertEqual(calls, ["inbound_sync", "bounce_sync"])
            paused = {
                x["name"]: x["result"] for x in background["steps"]
                if x["name"] not in O.PAUSED_BACKGROUND_ALLOWED_STEPS
            }
            self.assertTrue(paused)
            self.assertTrue(all(x.get("skipped") == "crm_paused" for x in paused.values()))

            calls.clear()
            manual = O.run_once(limit=2, requested_by="web")
            self.assertTrue(manual["ok"])
            self.assertEqual(calls, list(O.STEP_ORDER))
        finally:
            O.RUNTIME_CONTROL.automation_enabled = old_enabled


if __name__ == "__main__":
    unittest.main()
