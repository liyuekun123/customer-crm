import datetime
import json
import os
import tempfile
import unittest
from unittest import mock

import db
import state_invariant_watchdog as SIW
import task_work_service as TWS


class StateInvariantWatchdogTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="state-invariant-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = "2026-10-04 12:00:00"
        self.conn.execute(
            "INSERT INTO customers(id,name,status,created_at,updated_at) VALUES('CUS-I','Invariant Co','跟进中',?,?)",
            (now, now),
        )
        self.conn.commit()
        self.now = datetime.datetime(2026, 10, 4, 14, 0, 0)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _task(self, tid, state, due=None, next_worker=None):
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,action,due_date,status,kind,processing_state,next_worker_at,created_at,updated_at)
               VALUES(?, 'CUS-I','test',?,'open','action',?,?, '2026-10-04 12:00:00','2026-10-04 12:00:00')""",
            (tid, due, state, next_worker),
        )
        self.conn.commit()

    def test_repeated_watchdog_release_alerts_once_without_reopening_task(self):
        self._task("TSK-CHURN", "deferred", due="2026-10-01 11:00:00")
        for minute in (10, 20, 30, 40):
            self.conn.execute(
                """INSERT INTO change_log(entity,entity_id,field,old_value,new_value,
                     actor,changed_at) VALUES('tasks','TSK-CHURN','processing_state',
                     'deferred','idle','state_watchdog',?)""",
                (f"2026-10-04 13:{minute:02d}:00",),
            )
        self.conn.commit()
        for _ in range(2):
            out = SIW.reconcile(self.conn, now=self.now)
            self.assertEqual(out["state_churn"]["detected_count"], 1)
        notice = self.conn.execute(
            "SELECT occurrence_count FROM crm_notifications WHERE dedupe_key='task-state-churn:TSK-CHURN'"
        ).fetchone()
        self.assertEqual(notice[0], 1)
        self.assertEqual(self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id='TSK-CHURN'"
        ).fetchone()[0], "deferred")
        SIW.reconcile(self.conn, now=self.now + datetime.timedelta(hours=3))
        self.assertEqual(self.conn.execute(
            "SELECT is_resolved FROM crm_notifications WHERE dedupe_key='task-state-churn:TSK-CHURN'"
        ).fetchone()[0], 1)

    def test_recovered_loop_notifications_resolve_without_touching_tasks(self):
        import notification_service as NS
        for tid,state,status in (
            ("TSK-LOOP-DONE","done","done"),
            ("TSK-LOOP-READY","idle","open"),
            ("TSK-LOOP-STILL","loop_frozen","open"),
        ):
            self._task(tid,state,due="2026-10-04 11:00:00")
            self.conn.execute(
                "UPDATE tasks SET status=? WHERE id=?",(status,tid))
            NS.upsert_notification(
                self.conn,dedupe_key=(
                    "worker-transition-loop:"+tid+":would_prepare_followup_draft"),
                kind="worker_transition_loop",severity="warning",
                title="Worker 重复执行已自动冻结",
                customer_id="CUS-I",
            )
        self.conn.commit()
        first=SIW._resolve_recovered_transition_loop_alerts(self.conn)
        second=SIW._resolve_recovered_transition_loop_alerts(self.conn)
        self.assertEqual(first["resolved"],2)
        self.assertEqual(second["resolved"],0)
        for tid,expected in (
            ("TSK-LOOP-DONE",1),("TSK-LOOP-READY",1),("TSK-LOOP-STILL",0),
        ):
            row=self.conn.execute(
                "SELECT is_resolved FROM crm_notifications WHERE dedupe_key=?",
                ("worker-transition-loop:"+tid+":would_prepare_followup_draft",),
            ).fetchone()
            self.assertEqual(row["is_resolved"],expected)
        self.assertEqual(self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id='TSK-LOOP-STILL'"
        ).fetchone()[0],"loop_frozen")

    def test_specialist_orphan_approval_requires_human_not_resend(self):
        for tid,kind,state in (
            ("TSK-AP-CANCEL","lanjing_development_followup","awaiting_followup_approval"),
            ("TSK-AP-UNCERTAIN","no_reply_followup","awaiting_approval"),
        ):
            self._task(tid,state,due="2026-10-04 11:00:00")
            self.conn.execute("UPDATE tasks SET task_type=? WHERE id=?",(kind,tid))
        for mail,tid,status in (
            ("EML-CANCEL","TSK-AP-CANCEL","cancelled"),
            ("EML-UNCERTAIN","TSK-AP-UNCERTAIN","delivery_unconfirmed"),
        ):
            self.conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,task_id,to_addr,subject,body_text,status,
                     approval_status,created_at,updated_at)
                   VALUES (?,'CUS-I',?,'synthetic@example.test','Subject','Body',?,
                           ?,'2026-10-04 12:00:00','2026-10-04 12:00:00')""",
                (mail,tid,status,"approved" if status=="delivery_unconfirmed"
                 else "revoked"),
            )
        self.conn.commit()
        first=SIW._reconcile_specialist_approval_binding_gaps(self.conn)
        second=SIW._reconcile_specialist_approval_binding_gaps(self.conn)
        self.assertEqual(first["held_count"],2)
        self.assertEqual(second["held_count"],0)
        for tid in ("TSK-AP-CANCEL","TSK-AP-UNCERTAIN"):
            self.assertEqual(self.conn.execute(
                "SELECT processing_state FROM tasks WHERE id=?",(tid,)
            ).fetchone()[0],"needs_human")
            self.assertEqual(self.conn.execute(
                "SELECT COUNT(*) FROM crm_notifications WHERE dedupe_key=?",
                ("specialist-approval-binding:"+tid,),
            ).fetchone()[0],1)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM email_outbox WHERE id='EML-UNCERTAIN'"
        ).fetchone()[0],"delivery_unconfirmed")

    def test_sent_email_binding_repairs_open_task_and_reuses_existing_event(self):
        self._task("TSK-SENT-E", "awaiting_approval", due="2026-10-04 11:00:00")
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,occurred_at_bj,subject,created_at)
               VALUES('EVT-SENT-E','CUS-I','email','out','跟进','2026-10-04 12:05:00','Sent','2026-10-04 12:05:00')"""
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,task_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,crm_event_id,sent_at,created_at,updated_at
               ) VALUES(
                 'EML-SENT-E','CUS-I','TSK-SENT-E','buyer@example.com','Sent','Body',
                 'sent','approved','hash-sent-e','EVT-SENT-E','2026-10-04 12:05:00',
                 '2026-10-04 12:00:00','2026-10-04 12:05:00'
               )"""
        )
        self.conn.commit()
        before_outbox = self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0]
        out = SIW.reconcile(self.conn, now=self.now)
        self.conn.commit()
        self.assertEqual(out["sent_task_bindings"]["repaired_count"], 1)
        task = self.conn.execute("SELECT status,processing_state,sent_event_id FROM tasks WHERE id='TSK-SENT-E'").fetchone()
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["processing_state"], "done")
        self.assertEqual(task["sent_event_id"], "EVT-SENT-E")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], before_outbox)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM events WHERE id='EVT-SENT-E'").fetchone()[0], 1)

    def test_sent_whatsapp_binding_repairs_open_task_without_dispatching_again(self):
        self._task("TSK-SENT-W", "idle", due="2026-10-04 11:00:00")
        self.conn.execute(
            """INSERT INTO whatsapp_outbox(
                 id,customer_id,task_id,recipient_name,phone_e164,message,send_at_beijing,
                 status,approval_status,content_hash,bridge_task_id,executed_at,created_at,updated_at
               ) VALUES(
                 'WAO-SENT-W','CUS-I','TSK-SENT-W','Buyer','+8613800000000','Hello','2026-10-04 11:10:00',
                 'sent','approved','hash-sent-w','bridge-sent-w','2026-10-04 11:10:00',
                 '2026-10-04 11:00:00','2026-10-04 11:10:00'
               )"""
        )
        self.conn.commit()
        before_wa = self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0]
        out = SIW.reconcile(self.conn, now=self.now)
        self.conn.commit()
        self.assertEqual(out["sent_task_bindings"]["repaired_count"], 1)
        task = self.conn.execute("SELECT status,processing_state,sent_event_id FROM tasks WHERE id='TSK-SENT-W'").fetchone()
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["processing_state"], "done")
        self.assertTrue(task["sent_event_id"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], before_wa)
        self.assertTrue(self.conn.execute("SELECT sent_event_id FROM whatsapp_outbox WHERE id='WAO-SENT-W'").fetchone()[0])

    def test_multiple_sent_bindings_freeze_without_creating_successor_or_outbound(self):
        self._task("TSK-SENT-CONFLICT", "idle", due="2026-10-04 11:00:00")
        for oid, sent_at in (("EML-C1", "2026-10-04 11:01:00"), ("EML-C2", "2026-10-04 11:02:00")):
            self.conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,task_id,to_addr,subject,body_text,status,approval_status,
                     content_hash,sent_at,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,'sent','approved',?,?,?,?)""",
                (oid, "CUS-I", "TSK-SENT-CONFLICT", "buyer@example.com", "S", "B", "hash-" + oid, sent_at, sent_at, sent_at),
            )
        self.conn.commit()
        before_tasks = self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        before_outboxes = self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0]
        out = SIW.reconcile(self.conn, now=self.now)
        self.conn.commit()
        self.assertEqual(out["sent_task_bindings"]["conflict_count"], 1)
        task = self.conn.execute("SELECT status,processing_state FROM tasks WHERE id='TSK-SENT-CONFLICT'").fetchone()
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["processing_state"], "loop_frozen")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], before_tasks)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], before_outboxes)

    def test_pre_exhausted_auto_recoverable_gate_is_not_left_needs_human(self):
        self._task("TSK-GATE-EARLY", "needs_human", due="2026-10-04 13:00:00")
        import task_gate_service as TGS
        gate = TGS.upsert_gate(
            self.conn,
            task_id="TSK-GATE-EARLY",
            gate_type="no_timezone",
            gate_source="test",
            evidence={"reason":"country timezone still unresolved"},
            actor="test",
        )
        self.conn.execute(
            """UPDATE task_gates SET attempt_count=1,max_attempts=3,
               next_check_at='2026-10-08 10:00:00',last_result='still_blocked'
               WHERE id=?""",
            (gate["id"],),
        )
        self.conn.commit()
        out = SIW.reconcile(self.conn, now=self.now)
        self.conn.commit()
        self.assertEqual(out["premature_human_gates"]["repaired_count"], 1)
        task = self.conn.execute(
            "SELECT processing_state,due_date,next_worker_at,action FROM tasks WHERE id='TSK-GATE-EARLY'"
        ).fetchone()
        self.assertEqual(task["processing_state"], "idle")
        self.assertEqual(task["due_date"], "2026-10-08 10:00:00")
        self.assertEqual(task["next_worker_at"], "2026-10-08 10:00:00")
        self.assertIn("自动恢复中", task["action"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)

    def test_nonrecoverable_or_exhausted_gate_remains_needs_human(self):
        import task_gate_service as TGS
        self._task("TSK-GATE-MANUAL", "needs_human")
        TGS.upsert_gate(
            self.conn, task_id="TSK-GATE-MANUAL", gate_type="ambiguous_identity",
            gate_source="test", evidence={"reason":"two identities"}, actor="test",
        )
        self._task("TSK-GATE-EXH", "needs_human")
        exhausted = TGS.upsert_gate(
            self.conn, task_id="TSK-GATE-EXH", gate_type="no_contact",
            gate_source="test", evidence={"reason":"none after recovery"}, actor="test",
        )
        self.conn.execute(
            """UPDATE task_gates SET attempt_count=3,max_attempts=3,next_check_at=NULL,
               exhausted_at='2026-10-04 13:00:00' WHERE id=?""",
            (exhausted["id"],),
        )
        self.conn.commit()
        out = SIW.reconcile(self.conn, now=self.now)
        self.assertEqual(out["premature_human_gates"]["repaired_count"], 0)
        states = {
            r["id"]: r["processing_state"] for r in self.conn.execute(
                "SELECT id,processing_state FROM tasks WHERE id IN ('TSK-GATE-MANUAL','TSK-GATE-EXH')"
            )
        }
        self.assertEqual(states["TSK-GATE-MANUAL"], "needs_human")
        self.assertEqual(states["TSK-GATE-EXH"], "needs_human")

    def test_due_deferred_is_released_but_future_deferred_stays_frozen(self):
        self._task("TSK-DUE", "deferred", due="2026-10-04 13:00:00", next_worker="2026-10-04 13:00:00")
        self._task("TSK-FUT", "deferred", due="2026-10-04 13:00:00", next_worker="2026-10-04 16:00:00")
        self._task("TSK-NO-RETRY", "deferred", due="2026-10-01 13:00:00")
        out = SIW.reconcile(self.conn, now=self.now)
        self.conn.commit()
        self.assertEqual(out["deferred"]["released"], ["TSK-DUE"])
        self.assertEqual(self.conn.execute("SELECT processing_state FROM tasks WHERE id='TSK-DUE'").fetchone()[0], "idle")
        self.assertEqual(self.conn.execute("SELECT processing_state FROM tasks WHERE id='TSK-FUT'").fetchone()[0], "deferred")
        self.assertEqual(self.conn.execute("SELECT processing_state FROM tasks WHERE id='TSK-NO-RETRY'").fetchone()[0], "deferred")
        self.assertIn("TSK-NO-RETRY", out["deferred"]["ambiguous"])
        again = SIW.reconcile(self.conn, now=self.now)
        self.assertNotIn("TSK-NO-RETRY", again["deferred"]["released"])
        self.assertFalse(TWS.claim_task(self.conn, "TSK-NO-RETRY", worker_id="test", run_id="test", now=self.now))

    def test_expired_deferred_anchor_is_only_released_once(self):
        self._task("TSK-ONCE","deferred",
                   due="2026-10-04 13:00:00",
                   next_worker="2026-10-04 13:00:00")
        first=SIW.reconcile(self.conn,now=self.now)
        self.assertIn("TSK-ONCE",first["deferred"]["released"])
        self.conn.execute(
            "UPDATE tasks SET processing_state='deferred' WHERE id='TSK-ONCE'")
        self.conn.commit()
        second=SIW.reconcile(self.conn,now=self.now)
        self.assertNotIn("TSK-ONCE",second["deferred"]["released"])
        self.assertIn("TSK-ONCE",second["deferred"]["ambiguous"])
        self.assertEqual(self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id='TSK-ONCE'"
        ).fetchone()[0],"deferred")
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM crm_notifications WHERE "
            "dedupe_key='task-deferred-reused-anchor:TSK-ONCE'"
        ).fetchone())

    def test_orphan_awaiting_approval_repairs_to_idle_without_outbox(self):
        self._task("TSK-ORPHAN", "awaiting_approval", due="2026-10-04 13:00:00")
        out = SIW.reconcile(self.conn, now=self.now)
        self.conn.commit()
        self.assertEqual(out["approval_bindings"]["repaired"], ["TSK-ORPHAN"])
        state = self.conn.execute("SELECT processing_state FROM tasks WHERE id='TSK-ORPHAN'").fetchone()[0]
        self.assertEqual(state, "idle")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)

    def test_single_approval_binding_is_preserved(self):
        self._task("TSK-OK", "awaiting_approval")
        now = "2026-10-04 12:00:00"
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,task_id,status,approval_status,created_at,updated_at)
               VALUES('EML-I','CUS-I','TSK-OK','awaiting_approval','awaiting_approval',?,?)""",
            (now, now),
        )
        self.conn.commit()
        out = SIW.reconcile(self.conn, now=self.now)
        self.assertEqual(len(out["approval_bindings"]["valid"]), 1)
        self.assertEqual(self.conn.execute("SELECT processing_state FROM tasks WHERE id='TSK-OK'").fetchone()[0], "awaiting_approval")

    def _step(self, index, task_id, transition, executed, draft_mode=None):
        run_id = f"ORC-{task_id}-{index}"
        step_id = f"ORS-{task_id}-{index}"
        stamp = f"2026-10-04 13:{10+index:02d}:00"
        self.conn.execute(
            """INSERT INTO worker_orchestrator_runs(
                 id,mode,status,requested_limit,requested_by,started_at,finished_at,completed_steps,result_json,created_at,updated_at
               ) VALUES(?,'execute','completed',5,'test',?,?,10,'{}',?,?)""",
            (run_id, stamp, stamp, stamp, stamp),
        )
        payload = {
            ("draft_result" if draft_mode is not None else "result"): {
                "items": [{
                    "id": task_id,
                    "planned_action": {"action": transition},
                    **({"draft_mode": draft_mode} if draft_mode is not None else {
                        "safe_write": {"executed": executed, "reason": "test"}
                    }),
                }]
            }
        }
        self.conn.execute(
            """INSERT INTO worker_orchestrator_steps(
                 id,run_id,step_index,step_name,status,started_at,finished_at,result_json,created_at,updated_at
               ) VALUES(?,?,5,'general_task_worker','completed',?,?,?, ?,?)""",
            (step_id, run_id, stamp, stamp, json.dumps(payload), stamp, stamp),
        )

    def test_repeated_no_progress_transition_is_loop_frozen(self):
        self._task("TSK-LOOP", "idle", due="2026-10-04 11:00:00")
        for index in range(3):
            self._step(index, "TSK-LOOP", "would_check_for_changes", False)
        self.conn.commit()
        out = SIW.reconcile(self.conn, now=self.now)
        self.conn.commit()
        self.assertEqual(out["transition_loops"]["frozen_count"], 1)
        row = self.conn.execute("SELECT processing_state FROM tasks WHERE id='TSK-LOOP'").fetchone()
        self.assertEqual(row["processing_state"], "loop_frozen")
        notice = self.conn.execute("SELECT kind,is_resolved FROM crm_notifications WHERE dedupe_key LIKE 'worker-transition-loop:%'").fetchone()
        self.assertEqual(notice["kind"], "worker_transition_loop")
        self.assertEqual(notice["is_resolved"], 0)

    def test_approval_capacity_block_does_not_freeze_a_real_followup(self):
        self._task("TSK-CAPACITY", "idle", due="2026-10-04 11:00:00")
        for index in range(3):
            self._step(
                index, "TSK-CAPACITY", "would_prepare_followup_draft", False,
                draft_mode={
                    "executed": False, "action": "draft_blocked",
                    "generation_status": "blocked",
                    "block_reason": "approval_cap_reached:email_pending_approval_cap",
                },
            )
        self.conn.commit()
        out = SIW.reconcile(self.conn, now=self.now)
        self.assertEqual(out["transition_loops"]["frozen_count"], 0)
        self.assertEqual(
            self.conn.execute(
                "SELECT processing_state FROM tasks WHERE id='TSK-CAPACITY'"
            ).fetchone()[0], "idle"
        )

    def test_cached_provider_review_is_not_a_failed_worker_loop(self):
        self._task("TSK-REVIEW", "deferred", due="2026-10-04 11:00:00",
                   next_worker="2026-10-11 10:00:00")
        for index in range(3):
            self._step(
                index, "TSK-REVIEW", "would_prepare_followup_draft", False,
                draft_mode={
                    "executed": False, "action": "draft_blocked",
                    "generation_status": "needs_review", "block_reason": None,
                },
            )
        self.conn.commit()
        out = SIW.reconcile(self.conn, now=self.now)
        self.assertEqual(out["transition_loops"]["frozen_count"], 0)
        self.assertNotEqual(
            self.conn.execute(
                "SELECT processing_state FROM tasks WHERE id='TSK-REVIEW'"
            ).fetchone()[0], "loop_frozen"
        )

    def test_awaiting_capacity_retries_only_after_a_slot_opens(self):
        self._task("TSK-WAIT-SLOT", "awaiting_capacity", due="2026-10-04 11:00:00")
        self.conn.execute(
            """UPDATE tasks SET task_type='no_reply_followup',kind='follow_up',
                 is_send=1,rule_version=?,requires_approval=1,
                 auto_policy='prepare_followup',policy_json=?
               WHERE id='TSK-WAIT-SLOT'""",
            (TWS.TRP.TASK_RULE_VERSION, json.dumps({
                "on_reply": "analyze_reply",
                "on_no_reply": "prepare_followup",
                "after_max_attempts": "low_frequency",
                "channel": "email",
                "requires_approval": True,
            }),),
        )
        self.conn.commit()
        task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-WAIT-SLOT'"
        ).fetchone())
        classification = TWS.classify_task(task)
        with mock.patch.object(TWS.ABS, "check", return_value={"allowed": False}) as check:
            self.assertEqual(
                TWS._queue_bucket(self.conn, task, classification, self.now),
                "auto_future",
            )
            check.assert_called_once_with(self.conn, "email")
        with mock.patch.object(TWS.ABS, "check", return_value={"allowed": True}):
            self.assertEqual(
                TWS._queue_bucket(self.conn, task, classification, self.now),
                "auto_due",
            )

    def test_historical_ambiguous_followup_loop_gets_one_recovery_path_from_real_email_event(self):
        self._task("TSK-RECOVER", "deferred", due="2026-10-04 11:00:00", next_worker="2026-10-04 11:00:00")
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,occurred_at_bj,created_at)
               VALUES('EVT-RECOVER','CUS-I','email','out','跟进','2026-10-01 10:00:00','2026-10-01 10:00:00')"""
        )
        self.conn.execute("UPDATE tasks SET event_id='EVT-RECOVER' WHERE id='TSK-RECOVER'")
        for index in range(3):
            self._step(index, "TSK-RECOVER", "would_prepare_followup_draft", False)
        self.conn.commit()
        out = SIW.reconcile(self.conn, now=self.now)
        self.conn.commit()
        self.assertEqual(out["deferred"]["released"], ["TSK-RECOVER"])
        self.assertEqual(out["transition_loops"]["frozen_count"], 0)
        self.assertEqual(out["transition_loops"]["recoverable_skips"][0]["task_id"], "TSK-RECOVER")
        self.assertEqual(self.conn.execute("SELECT processing_state FROM tasks WHERE id='TSK-RECOVER'").fetchone()[0], "idle")

    def test_historical_email_loop_does_not_refreeze_task_after_policy_moves_to_whatsapp(self):
        self._task("TSK-WA-RECOVER", "idle", due="2026-10-04 11:00:00")
        self.conn.execute(
            """UPDATE tasks SET
                 task_type='no_reply_followup',
                 auto_policy='prepare_whatsapp',
                 policy_json=?
               WHERE id='TSK-WA-RECOVER'""",
            (json.dumps({
                "on_reply": "analyze_reply",
                "on_no_reply": "prepare_followup",
                "after_max_attempts": "low_frequency",
                "channel": "whatsapp",
                "requires_approval": True,
            }),),
        )
        for index in range(3):
            self._step(
                index,
                "TSK-WA-RECOVER",
                "would_prepare_followup_draft",
                False,
            )
        self.conn.commit()
        out = SIW.reconcile(self.conn, now=self.now)
        self.conn.commit()
        self.assertEqual(out["transition_loops"]["frozen_count"], 0)
        skip = out["transition_loops"]["recoverable_skips"][0]
        self.assertEqual(skip["task_id"], "TSK-WA-RECOVER")
        self.assertEqual(skip["reason"], "task_policy_now_routes_whatsapp")
        self.assertEqual(
            self.conn.execute(
                "SELECT processing_state FROM tasks WHERE id='TSK-WA-RECOVER'"
            ).fetchone()[0],
            "idle",
        )

    def test_successful_transition_in_window_prevents_loop_freeze(self):
        self._task("TSK-OKLOOP", "idle", due="2026-10-04 11:00:00")
        for index, executed in enumerate((False, False, True, False)):
            self._step(index, "TSK-OKLOOP", "same", executed)
        self.conn.commit()
        out = SIW.reconcile(self.conn, now=self.now)
        self.assertEqual(out["transition_loops"]["frozen_count"], 0)
        self.assertEqual(self.conn.execute("SELECT processing_state FROM tasks WHERE id='TSK-OKLOOP'").fetchone()[0], "idle")


if __name__ == "__main__":
    unittest.main()
