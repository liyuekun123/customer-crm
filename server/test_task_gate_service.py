import os
import datetime
import tempfile
import unittest

import db
import agent_work_service as AWS
import task_gate_service as TGS


class TaskGateServiceTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="task-gate-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-G1','Gate Test Co','跟进中',?,?)""",
            (now, now),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def add_task(self, tid="TSK-G1", *, processing_state="needs_human",
                 task_type="human_review", note=""):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,priority,note,status,
                 created_at,updated_at,is_send,processing_state,task_type,
                 attempt_index,max_attempts
               ) VALUES(?,?,?,?,?,'A',?,'open',?,?,0,?,?,?,?)""",
            (
                tid, "CUS-G1", "Agent停在人工门禁", now[:16], "action", note,
                now, now, processing_state, task_type, 0, 3,
            ),
        )
        self.conn.commit()

    def test_contract_contains_all_p41_gate_types(self):
        c = TGS.contract()
        self.assertFalse(c["send_authority"])
        self.assertTrue(c["one_open_gate_per_task"])
        self.assertEqual(set(c["gate_types"]), {
            "no_valid_email", "no_confirmed_whatsapp", "no_contact",
            "ambiguous_identity", "no_timezone", "provider_failure",
            "website_unavailable", "repeated_research_exhausted",
        })

    def test_upsert_same_gate_is_idempotent_and_new_type_supersedes(self):
        self.add_task()
        first = TGS.upsert_gate(
            self.conn, task_id="TSK-G1", gate_type="no_contact",
            gate_source="test", evidence={"reason":"none"}, actor="test",
        )
        second = TGS.upsert_gate(
            self.conn, task_id="TSK-G1", gate_type="no_contact",
            gate_source="test2", evidence={"reason":"still none"}, actor="test",
        )
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM task_gates WHERE task_id='TSK-G1' AND status='open'"
            ).fetchone()[0],
            1,
        )
        third = TGS.upsert_gate(
            self.conn, task_id="TSK-G1", gate_type="no_timezone",
            gate_source="timing", evidence={"reason":"missing tz"}, actor="test",
        )
        self.assertNotEqual(first["id"], third["id"])
        rows = [dict(r) for r in self.conn.execute(
            "SELECT gate_type,status FROM task_gates WHERE task_id='TSK-G1' ORDER BY created_at,id"
        )]
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["gate_type"]: r["status"] for r in rows}, {
            "no_contact":"superseded", "no_timezone":"open",
        })

    def test_resolve_gate_preserves_history(self):
        self.add_task()
        gate = TGS.upsert_gate(
            self.conn, task_id="TSK-G1", gate_type="provider_failure",
            gate_source="provider", evidence={"error":"timeout"}, actor="test",
        )
        resolved = TGS.resolve_gate(
            self.conn, "TSK-G1", reason="provider recovered", actor="test",
        )
        self.assertEqual(resolved["id"], gate["id"])
        self.assertEqual(resolved["status"], "resolved")
        self.assertTrue(resolved["resolved_at"])
        self.assertEqual(TGS.current_gate(self.conn, "TSK-G1"), None)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM task_gates WHERE task_id='TSK-G1'").fetchone()[0],
            1,
        )

    def test_classifier_covers_all_p41_types(self):
        cases = [
            ("没有通过 MX 的邮箱", {"channel":"email"}, "no_valid_email"),
            ("WhatsApp 未确认账号", {"channel":"whatsapp"}, "no_confirmed_whatsapp"),
            ("入 CRM 后没有可用联系人", {}, "no_contact"),
            ("联系人身份 ambiguous，无法唯一确认", {}, "ambiguous_identity"),
            ("客户时区缺失，无法计算安全发送时间", {}, "no_timezone"),
            ("AI Provider unavailable", {"failure_kind":"provider_unavailable"}, "provider_failure"),
            ("官网不可用 website unavailable", {}, "website_unavailable"),
            ("重复研究已耗尽", {"attempts":3,"max_attempts":3}, "repeated_research_exhausted"),
        ]
        for reason, kwargs, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(TGS.classify_reason(reason, **kwargs), expected)

    def test_agent_human_gate_and_provider_wait_write_structured_gate(self):
        tid = AWS._ensure_human_gate_task(
            self.conn, "CUS-G1", "PRO-G1", "入 CRM 后没有可用联系人",
            gate_type="no_contact",
            evidence={"source_test":True},
        )
        gate = TGS.current_gate(self.conn, tid)
        self.assertEqual(gate["gate_type"], "no_contact")
        self.assertEqual(gate["gate_source"], "agent_initial")
        self.assertTrue(gate["evidence"]["source_test"])

        # Resolve the first task to keep the provider wait test semantically separate.
        self.conn.execute("UPDATE tasks SET status='closed' WHERE id=?", (tid,))
        TGS.resolve_gate(self.conn, tid, reason="test transition", actor="test")
        provider_tid = AWS._ensure_provider_wait_task(
            self.conn, "CUS-G1", "PRO-G2", "email", "Provider timeout",
            {"provider_attempts":2,"provider_errors":["timeout"]}, "recommended",
        )
        provider_gate = TGS.current_gate(self.conn, provider_tid)
        self.assertEqual(provider_gate["gate_type"], "provider_failure")
        self.assertEqual(provider_gate["attempt_count"], 0)
        self.assertEqual(provider_gate["max_attempts"], 3)
        self.assertEqual(provider_gate["evidence"]["provider_attempts"], 2)

    def test_p42_recovery_schedule_immediate_7d_30d_then_exhausted(self):
        self.add_task("TSK-G-SCHED")
        gate = TGS.upsert_gate(
            self.conn, task_id="TSK-G-SCHED", gate_type="no_contact",
            gate_source="test", evidence={"reason":"none"}, actor="test",
        )
        base = "2026-10-01 10:00:00"
        self.conn.execute(
            """UPDATE task_gates
               SET entered_at=?,next_check_at=?,last_checked_at=?,updated_at=?
               WHERE id=?""",
            (base, base, base, base, gate["id"]),
        )
        gate = TGS.current_gate(self.conn, "TSK-G-SCHED")
        state0 = TGS.recovery_state(
            gate, now=datetime.datetime(2026, 10, 1, 10, 0, 0)
        )
        self.assertEqual(state0["state"], "due")
        self.assertTrue(state0["due"])
        self.assertEqual(state0["attempt_count"], 0)
        self.assertEqual(state0["max_attempts"], 3)
        self.assertEqual(state0["next_check_at"], base)

        first = TGS.record_recovery_check(
            self.conn, "TSK-G-SCHED",
            result="still_blocked", checked_at=base, actor="test",
        )
        self.assertTrue(first["advanced"])
        self.assertEqual(first["gate"]["attempt_count"], 1)
        self.assertEqual(first["gate"]["next_check_at"], "2026-10-08 10:00:00")
        self.assertIsNone(first["gate"]["exhausted_at"])

        duplicate = TGS.record_recovery_check(
            self.conn, "TSK-G-SCHED",
            result="still_blocked", checked_at=base, actor="test",
        )
        self.assertFalse(duplicate["advanced"])
        self.assertEqual(duplicate["reason"], "not_due")
        self.assertEqual(duplicate["gate"]["attempt_count"], 1)

        # Re-observing the same Gate must refresh evidence without resetting schedule.
        TGS.upsert_gate(
            self.conn, task_id="TSK-G-SCHED", gate_type="no_contact",
            gate_source="test_refresh", evidence={"reason":"still none"}, actor="test",
        )
        refreshed = TGS.current_gate(self.conn, "TSK-G-SCHED")
        self.assertEqual(refreshed["attempt_count"], 1)
        self.assertEqual(refreshed["next_check_at"], "2026-10-08 10:00:00")

        second = TGS.record_recovery_check(
            self.conn, "TSK-G-SCHED",
            result="still_blocked", checked_at="2026-10-08 10:00:00", actor="test",
        )
        self.assertEqual(second["gate"]["attempt_count"], 2)
        self.assertEqual(second["gate"]["next_check_at"], "2026-11-07 10:00:00")

        third = TGS.record_recovery_check(
            self.conn, "TSK-G-SCHED",
            result="still_blocked", checked_at="2026-11-07 10:00:00", actor="test",
        )
        self.assertTrue(third["advanced"])
        self.assertEqual(third["reason"], "exhausted")
        self.assertEqual(third["gate"]["attempt_count"], 3)
        self.assertIsNone(third["gate"]["next_check_at"])
        self.assertEqual(third["gate"]["exhausted_at"], "2026-11-07 10:00:00")
        self.assertEqual(third["recovery"]["state"], "exhausted")

        fourth = TGS.record_recovery_check(
            self.conn, "TSK-G-SCHED",
            result="still_blocked", checked_at="2026-12-07 10:00:00", actor="test",
        )
        self.assertFalse(fourth["advanced"])
        self.assertEqual(fourth["reason"], "already_exhausted")
        self.assertEqual(fourth["gate"]["attempt_count"], 3)

    def test_p42_legacy_gate_preview_does_not_count_initialization_as_attempt(self):
        self.add_task("TSK-G-LEG")
        gate = TGS.upsert_gate(
            self.conn, task_id="TSK-G-LEG", gate_type="no_timezone",
            gate_source="test", evidence={"reason":"tz"}, actor="test",
        )
        self.conn.execute(
            """UPDATE task_gates
               SET schedule_version='p4.1-legacy',next_check_at=NULL,
                   attempt_count=0,max_attempts=1,last_recovery_at=NULL,
                   last_result=NULL,exhausted_at=NULL
               WHERE id=?""",
            (gate["id"],),
        )
        legacy = TGS.current_gate(self.conn, "TSK-G-LEG")
        state = TGS.recovery_state(
            legacy, now=datetime.datetime(2026, 12, 1, 0, 0, 0)
        )
        self.assertFalse(state["initialized"])
        self.assertEqual(state["state"], "due")
        initialized = TGS.initialize_recovery_schedule(
            self.conn, "TSK-G-LEG", actor="test"
        )
        self.assertEqual(initialized["attempt_count"], 0)
        self.assertEqual(initialized["max_attempts"], 3)
        self.assertEqual(initialized["schedule_version"], "gate-recovery-v1")
        self.assertEqual(initialized["next_check_at"], initialized["entered_at"])
        self.assertIsNone(initialized["last_recovery_at"])

    def test_p42_resolved_gate_is_not_scheduled_or_advanced(self):
        self.add_task("TSK-G-RES")
        gate = TGS.upsert_gate(
            self.conn, task_id="TSK-G-RES", gate_type="provider_failure",
            gate_source="test", evidence={"reason":"provider"}, actor="test",
        )
        TGS.resolve_gate(
            self.conn, "TSK-G-RES", reason="provider recovered", actor="test"
        )
        stored = dict(self.conn.execute(
            "SELECT * FROM task_gates WHERE id=?", (gate["id"],)
        ).fetchone())
        state = TGS.recovery_state(stored)
        self.assertEqual(state["state"], "inactive")
        with self.assertRaises(TGS.GateError):
            TGS.record_recovery_check(
                self.conn, "TSK-G-RES",
                result="still_blocked", checked_at="2026-10-01 10:00:00",
                actor="test",
            )

    def test_p42_recovery_queue_preview_is_read_only(self):
        self.add_task("TSK-G-Q1")
        gate = TGS.upsert_gate(
            self.conn, task_id="TSK-G-Q1", gate_type="no_contact",
            gate_source="test", evidence={"reason":"none"}, actor="test",
        )
        base = "2026-10-01 10:00:00"
        self.conn.execute(
            """UPDATE task_gates
               SET entered_at=?,next_check_at=?,last_checked_at=?,updated_at=?
               WHERE id=?""",
            (base, base, base, base, gate["id"]),
        )
        self.conn.commit()
        old_get = TGS.get_conn
        TGS.get_conn = lambda: db.get_conn(self.path)
        try:
            before = dict(self.conn.execute(
                """SELECT attempt_count,next_check_at,last_recovery_at,last_result,
                          exhausted_at,updated_at
                   FROM task_gates WHERE id=?""",
                (gate["id"],),
            ).fetchone())
            preview = TGS.recovery_queue_preview(
                now=datetime.datetime(2026, 10, 1, 10, 0, 0)
            )
            after = dict(self.conn.execute(
                """SELECT attempt_count,next_check_at,last_recovery_at,last_result,
                          exhausted_at,updated_at
                   FROM task_gates WHERE id=?""",
                (gate["id"],),
            ).fetchone())
        finally:
            TGS.get_conn = old_get
        self.assertEqual(before, after)
        self.assertEqual(preview["count"], 1)
        self.assertEqual(preview["due"], 1)
        self.assertEqual(preview["scheduled"], 0)
        self.assertEqual(preview["exhausted"], 0)
        self.assertEqual(preview["needs_initialization"], 0)
        self.assertEqual(preview["items"][0]["recovery"]["attempt_count"], 0)

    def test_backfill_preview_is_read_only_and_infers_legacy_needs_human(self):
        self.add_task(
            "TSK-G-BACK",
            note="所有已确认联系人都没有通过 MX 的邮箱，也没有已确认 WhatsApp",
        )
        old_get = TGS.get_conn
        TGS.get_conn = lambda: db.get_conn(self.path)
        try:
            before = self.conn.execute("SELECT COUNT(*) FROM task_gates").fetchone()[0]
            preview = TGS.backfill_preview()
            after = self.conn.execute("SELECT COUNT(*) FROM task_gates").fetchone()[0]
        finally:
            TGS.get_conn = old_get
        self.assertEqual(before, 0)
        self.assertEqual(after, 0)
        item = next(x for x in preview["items"] if x["task_id"]=="TSK-G-BACK")
        self.assertEqual(item["inferred"]["gate_type"], "no_valid_email")


if __name__ == "__main__":
    unittest.main()
