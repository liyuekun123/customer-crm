import datetime
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import db
import migrate as MIG
import task_rule_policy as TRP
import task_work_service as TWS
import opportunity_service as OPS


class TaskWorkServiceTests(unittest.TestCase):
    def setUp(self):
        # Synthetic draft-mode tests must not depend on today's REAL Codex
        # quota state. The separate quota guard has its own focused tests.
        quota=patch.object(TWS.AIP,'quota_wait_state',return_value=False)
        quota.start();self.addCleanup(quota.stop)
        # This suite's fixed 2026-09-30 synthetic task fixtures are intended
        # to exercise provider/approval gates, not the live 45-day stale-task
        # guard. Keep the production limit unchanged and validate age policy
        # separately in email_followup_service tests.
        import email_followup_service as EFS
        old_age=patch.object(EFS,'_MAX_OVERDUE_DAYS',999)
        old_age.start();self.addCleanup(old_age.stop)
        fd, self.path = tempfile.mkstemp(prefix="task-work-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        self.old_get_conn = TWS.get_conn
        TWS.get_conn = lambda: db.get_conn(self.path)
        self.now = datetime.datetime(2026, 9, 30, 16, 0, 0)
        self.old_now = TWS._now
        TWS._now = lambda now=None: now or self.now
        self.old_now_str = TWS.now_str
        TWS.now_str = lambda: self.now.strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-TEST','Task Test Co','已发邮件',?,?)""",
            (db.now_str(), db.now_str()),
        )
        self.conn.commit()

    def tearDown(self):
        TWS.get_conn = self.old_get_conn
        TWS._now = self.old_now
        TWS.now_str = self.old_now_str
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def add_task(
        self, tid, action, *, note="", kind="action", due="2026-09-30 15:00:00",
        is_send=0, customer_id="CUS-TEST",
    ):
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,priority,note,status,
                 created_at,updated_at,is_send
               ) VALUES(?,?,?,?,?,'A',?,'open',?,?,?)""",
            (
                tid, customer_id, action, due, kind, note,
                db.now_str(), db.now_str(), is_send,
            ),
        )
        self.conn.commit()

    def test_classifier_covers_p1_task_types(self):
        self.conn.commit()

    def set_structured(
        self, tid, task_type, policy, *, auto_policy=None, max_attempts=None,
        requires_approval=True,
    ):
        self.conn.execute(
            """UPDATE tasks SET
                 task_type=?,rule_version=?,requires_approval=?,auto_policy=?,
                 policy_json=?,attempt_index=0,max_attempts=?,worker_state='pending'
               WHERE id=?""",
            (
                task_type,
                TRP.TASK_RULE_VERSION,
                1 if requires_approval else 0,
                auto_policy,
                TRP.policy_to_json(
                    policy, default_requires_approval=requires_approval
                ),
                max_attempts,
                tid,
            ),
        )
        self.conn.commit()

    def test_classifier_covers_p1_task_types(self):
        cases = [
            ("处理客户新回复（Email）：Need price", "", "action", 0, "reply_review"),
            ("检查退信并寻找替代联系人", "", "action", 0, "bounce_recovery"),
            ("LinkedIn联系采购负责人", "", "action", 0, "linkedin_manual"),
            ("电话确认采购负责人", "", "action", 0, "phone_manual"),
            ("确认报价和付款条款", "", "action", 0, "human_only"),
            ("首轮开发：确认添加剂采购范围", "", "action", 1, "first_touch"),
            ("按推荐时间发邮件；无回复后手动WhatsApp/备用渠道", "", "action", 0, "first_touch"),
            ("按顺序发送；邮件未回复后再WhatsApp/备用渠道", "", "action", 0, "first_touch"),
            ("若无回复，准备一次简短跟进", "", "follow_up", 1, "no_reply_followup"),
            ("低频复核客户是否有新项目", "", "waiting", 0, "low_frequency_review"),
            ("无新证据则暂停并安静收尾", "", "waiting", 0, "pause_if_no_change"),
            ("继续寻找采购/R&D联系人", "", "action", 0, "contact_research"),
            ("内部复核是否出现新项目", "", "waiting", 0, "internal_review"),
            ("等待客户回复后再判断", "", "waiting", 0, "waiting_reply"),
            ("内部复核客户是否有人工回复/退信", "", "waiting", 0, "internal_review"),
        ]
        for idx, (action, note, kind, is_send, expected) in enumerate(cases):
            with self.subTest(expected=expected):
                result = TWS.classify_task({
                    "id": f"T{idx}", "action": action, "note": note,
                    "kind": kind, "is_send": is_send,
                })
                self.assertEqual(result["inferred_task_type"], expected)
                self.assertEqual(
                    result["inference_rule_version"], TWS.RULE_VERSION
                )
                self.assertTrue(result["inference_source"].startswith("rule:"))
                self.assertGreater(result["inference_confidence"], 0)

    def test_reply_and_contact_history_do_not_override_current_technical_evidence_action(self):
        result = TWS.classify_task({
            "id": "TSK-HIST-REPLY",
            "action": "取得实际APP/ADP供应牌号与AP422/OP1230规格对照或ABS 1.4/1.6 mm原始UL94报告；HIPS同条件证据不足则明确记录无证据",
            "note": (
                "历史记录：2026-09-30内部复核是否有客户新回复。"
                "剩余动作曾包含取得供应商/技术联系渠道；当前唯一依赖是供应商技术证据。"
            ),
            "kind": "waiting",
            "is_send": 0,
        })
        self.assertEqual(result["inferred_task_type"], "internal_review")
        self.assertEqual(result["inference_source"], "rule:technical_evidence_review")

    def test_classification_audit_sync_fills_only_audit_fields_and_is_idempotent(self):
        self.add_task(
            "TSK-AUDIT-CLASS",
            "若无回复，准备一次简短跟进",
            kind="follow_up",
            is_send=1,
        )
        before = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-AUDIT-CLASS'"
        ).fetchone())
        snap = TWS.classification_audit_snapshot(conn=self.conn)
        self.assertFalse(snap["complete"])
        self.assertEqual(snap["counts"]["missing"], 1)

        first = TWS.sync_classification_audit(conn=self.conn)
        self.conn.commit()
        after = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-AUDIT-CLASS'"
        ).fetchone())
        self.assertEqual(first["changed"], 1)
        self.assertEqual(after["inferred_task_type"], "no_reply_followup")
        self.assertEqual(after["inference_source"], "rule:no_reply")
        self.assertGreater(after["inference_confidence"], 0)
        self.assertEqual(after["inference_rule_version"], TWS.RULE_VERSION)

        for field in (
            "status", "due_date", "kind", "action", "note", "processing_state",
            "claimed_by", "claimed_at", "lease_until", "last_run_id",
            "last_worker_at", "updated_at",
        ):
            self.assertEqual(after[field], before[field], field)

        second = TWS.sync_classification_audit(conn=self.conn)
        self.conn.commit()
        self.assertEqual(second["changed"], 0)
        snap2 = TWS.classification_audit_snapshot(conn=self.conn)
        self.assertTrue(snap2["complete"])
        self.assertEqual(snap2["counts"]["ok"], 1)
        self.assertEqual(snap2["counts"]["missing"], 0)

    def test_structured_classifier_ignores_misleading_action_and_note(self):
        self.add_task(
            "TSK-STRUCT-CLASS",
            "LinkedIn联系采购负责人",
            note="电话确认后再处理",
            kind="waiting",
        )
        self.set_structured(
            "TSK-STRUCT-CLASS",
            "waiting_reply",
            {
                "on_reply": "analyze_reply",
                "channel": "email",
                "requires_approval": False,
            },
            requires_approval=False,
        )
        task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-STRUCT-CLASS'"
        ).fetchone())
        result = TWS.classify_task(task)
        self.assertEqual(result["inferred_task_type"], "waiting_reply")
        self.assertEqual(result["inference_source"], "structured:task_rule")
        self.assertTrue(result["structured_rule_valid"])

    def test_invalid_structured_policy_fails_closed_without_legacy_fallback(self):
        self.add_task(
            "TSK-STRUCT-BAD",
            "若无回复，准备一次简短跟进",
            kind="follow_up",
            is_send=1,
        )
        self.conn.execute(
            """UPDATE tasks SET
                 task_type='no_reply_followup',rule_version='task-rule-v1',
                 requires_approval=1,policy_json='{"on_no_reply":"send_now"}'
               WHERE id='TSK-STRUCT-BAD'"""
        )
        self.conn.commit()
        task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-STRUCT-BAD'"
        ).fetchone())
        result = TWS.classify_task(task)
        self.assertEqual(result["inferred_task_type"], "human_only")
        self.assertEqual(result["inference_source"], "structured:invalid_policy")
        self.assertFalse(result["structured_rule_valid"])

    def test_structured_no_reply_policy_drives_plan_not_action_text(self):
        self.add_task(
            "TSK-STRUCT-FOLLOW",
            "无回复则转低频，不要继续发送",
            kind="follow_up",
            is_send=1,
        )
        self.set_structured(
            "TSK-STRUCT-FOLLOW",
            "no_reply_followup",
            {
                "on_reply": "analyze_reply",
                "on_no_reply": "prepare_followup",
                "after_max_attempts": "low_frequency",
                "channel": "email",
                "requires_approval": True,
            },
            auto_policy="prepare_followup",
            max_attempts=2,
            requires_approval=True,
        )
        self._seed_sent_email(
            "TSK-STRUCT-FOLLOW",
            outbox_id="EML-STRUCT-FOLLOW",
        )
        context = TWS.load_task_context(self.conn, "TSK-STRUCT-FOLLOW")
        classification = TWS.classify_task(context["task"])
        facts = TWS.evaluate_task_facts(context, classification)
        plan = TWS.plan_task_action(context, classification, facts)
        self.assertEqual(facts["attempt_count"], 1)
        self.assertFalse(facts["max_attempts_reached"])
        self.assertEqual(plan["action"], "would_prepare_followup_draft")

    def test_structured_whatsapp_no_reply_routes_to_whatsapp_draft(self):
        self.add_task(
            "TSK-STRUCT-WA-FOLLOW",
            "第7-10天跟进",
            kind="follow_up",
            is_send=1,
        )
        self.set_structured(
            "TSK-STRUCT-WA-FOLLOW",
            "no_reply_followup",
            {
                "on_reply": "analyze_reply",
                "on_no_reply": "prepare_followup",
                "after_max_attempts": "low_frequency",
                "channel": "whatsapp",
                "requires_approval": True,
            },
            auto_policy="prepare_whatsapp",
            max_attempts=4,
            requires_approval=True,
        )
        self._seed_sent_email(
            "TSK-STRUCT-WA-FOLLOW",
            outbox_id="EML-STRUCT-WA-FOLLOW",
        )
        context = TWS.load_task_context(self.conn, "TSK-STRUCT-WA-FOLLOW")
        classification = TWS.classify_task(context["task"])
        facts = TWS.evaluate_task_facts(context, classification)
        plan = TWS.plan_task_action(context, classification, facts)
        self.assertTrue(facts["may_prepare_draft"])
        self.assertEqual(plan["action"], "would_prepare_followup_whatsapp_draft")

    def test_whatsapp_followup_generator_creates_only_approval_gated_draft(self):
        import email_ai_provider as AIP

        self.conn.execute(
            """UPDATE customers SET country='印度尼西亚',tz='Asia/Jakarta',
                      status='已发WhatsApp'
               WHERE id='CUS-TEST'"""
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,whatsapp,is_primary,is_do_not_send
               ) VALUES(
                 'CON-WA-FOLLOW','CUS-TEST','Sales Team','Sales',
                 '+6281257779171',1,0
               )"""
        )
        self.add_task(
            "TSK-WA-GEN",
            "第7-10天跟进",
            kind="follow_up",
            is_send=1,
        )
        self.set_structured(
            "TSK-WA-GEN",
            "no_reply_followup",
            {
                "on_reply": "analyze_reply",
                "on_no_reply": "prepare_followup",
                "after_max_attempts": "low_frequency",
                "channel": "whatsapp",
                "requires_approval": True,
            },
            auto_policy="prepare_whatsapp",
            max_attempts=4,
            requires_approval=True,
        )
        self.conn.execute(
            """INSERT INTO whatsapp_outbox(
                 id,customer_id,contact_id,task_id,recipient_name,phone_e164,message,
                 send_at_beijing,mode,status,approval_status,content_hash,extension_status,
                 executed_at,created_at,updated_at
               ) VALUES(
                 'WAO-WA-GEN-PARENT','CUS-TEST','CON-WA-FOLLOW',NULL,'Sales Team',
                 '6281257779171','First outreach','2026-09-28 11:30','auto_send',
                 'sent','approved','parent-hash','sent','2026-09-28 11:34:05',
                 '2026-09-28 11:30:00','2026-09-28 11:34:05'
               )"""
        )
        self.conn.commit()

        old_generate = AIP.generate_followup
        old_status = AIP.provider_status
        AIP.generate_followup = lambda context: {
            "summary": "WhatsApp follow-up",
            "focus_products": [],
            "suggested_subject": "",
            "suggested_body": (
                "Hello, I am following up on my previous WhatsApp message. "
                "Could you please connect me with the colleague responsible for "
                "raw-material purchasing or technical evaluation?"
            ),
            "confidence": 0.95,
            "risk_flags": [],
        }
        AIP.provider_status = lambda: {
            "configured": True,
            "mode": "test",
            "effective_model": "test",
        }
        try:
            result = TWS._generate_followup_whatsapp_draft(self.conn, "TSK-WA-GEN")
        finally:
            AIP.generate_followup = old_generate
            AIP.provider_status = old_status

        self.assertEqual(result["status"], "generated")
        self.assertEqual(result["channel"], "whatsapp")
        self.assertTrue(result["created_draft"])
        row = self.conn.execute(
            "SELECT * FROM whatsapp_outbox WHERE id=?", (result["outbox_id"],)
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["task_id"], "TSK-WA-GEN")
        self.assertEqual(row["contact_id"], "CON-WA-FOLLOW")
        self.assertEqual(row["phone_e164"], "6281257779171")
        self.assertEqual(row["status"], "awaiting_approval")
        self.assertEqual(row["approval_status"], "awaiting_approval")
        self.assertIsNone(row["approved_at"])
        self.assertIsNone(row["scheduled_at"])
        self.assertIsNone(row["executed_at"])

    def test_structured_max_attempts_routes_to_policy_after_max(self):
        self.add_task(
            "TSK-STRUCT-MAX",
            "准备一次跟进",
            kind="follow_up",
            is_send=1,
        )
        self.set_structured(
            "TSK-STRUCT-MAX",
            "no_reply_followup",
            {
                "on_reply": "analyze_reply",
                "on_no_reply": "prepare_followup",
                "after_max_attempts": "low_frequency",
                "channel": "email",
                "requires_approval": True,
            },
            auto_policy="prepare_followup",
            max_attempts=1,
            requires_approval=True,
        )
        self._seed_sent_email(
            "TSK-STRUCT-MAX",
            outbox_id="EML-STRUCT-MAX",
        )
        context = TWS.load_task_context(self.conn, "TSK-STRUCT-MAX")
        classification = TWS.classify_task(context["task"])
        facts = TWS.evaluate_task_facts(context, classification)
        plan = TWS.plan_task_action(context, classification, facts)
        self.assertTrue(facts["max_attempts_reached"])
        self.assertEqual(plan["action"], "would_roll_low_frequency_review")
        self.assertTrue(plan["terminal_for_task"])

    def test_p2_task_rule_schema_is_nullable_and_classifier_version_is_separate(self):
        expected = {
            "task_type", "rule_version", "trigger_type", "trigger_at",
            "attempt_index", "max_attempts", "requires_approval", "auto_policy",
            "policy_json", "source_task_id", "source_event_id", "worker_state",
            "last_worker_at", "next_worker_at", "inference_rule_version",
        }
        cols = {
            r["name"] for r in self.conn.execute("PRAGMA table_info(tasks)")
        }
        self.assertTrue(expected.issubset(cols))

        self.add_task("TSK-P2-LEGACY", "内部复核是否出现新项目", kind="waiting")
        self.conn.execute(
            """UPDATE tasks SET rule_version='task-classifier-v1'
               WHERE id='TSK-P2-LEGACY'"""
        )
        self.conn.commit()

        moved = MIG.backfill_task_rule_schema(self.conn)
        self.assertEqual(moved, 1)
        row = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-P2-LEGACY'"
        ).fetchone())
        self.assertEqual(row["inference_rule_version"], "task-classifier-v1")
        self.assertIsNone(row["rule_version"])
        for field in (
            "task_type", "trigger_type", "trigger_at", "attempt_index",
            "max_attempts", "requires_approval", "auto_policy", "policy_json",
            "source_task_id", "source_event_id", "worker_state", "next_worker_at",
        ):
            self.assertIsNone(row[field], field)

        classification = TWS.classify_task(row)
        TWS._persist_classification_audit(
            self.conn, "TSK-P2-LEGACY", classification, run_id="shadow-p2-schema"
        )
        row2 = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-P2-LEGACY'"
        ).fetchone())
        self.assertEqual(row2["inference_rule_version"], TWS.RULE_VERSION)
        self.assertIsNone(row2["rule_version"])
        self.assertIsNone(row2["task_type"])

    def test_queue_separates_auto_future_manual_approval_paused_and_unsupported(self):
        self.add_task("TSK-AUTO", "若无回复，准备一次简短跟进")
        self.add_task(
            "TSK-FUTURE", "内部复核是否出现新项目",
            due="2026-10-02 10:00:00",
        )
        self.add_task("TSK-MANUAL", "LinkedIn联系采购负责人")
        self.add_task(
            "TSK-MANUAL-READY", "LinkedIn联系采购负责人",
            note=(
                "【LinkedIn AI准备】\n"
                "LinkedIn：https://www.linkedin.com/in/ready-person\n"
                "AI文案来源=Provider/test-model；prompt=linkedin-outreach-v1-researched；confidence=0.90\n"
                "背调依据：官网职位与联系人资料\n"
                "履历核验：current；依据：当前公开资料确认仍任职目标公司\n"
                "连接邀请备注：Hi, I would value connecting regarding additive sourcing.\n"
                "通过后消息：Hi, could you advise who handles additive sourcing?"
            ),
        )
        self.add_task("TSK-UNKNOWN", "整理一下这个事项")
        self.add_task("TSK-APPROVAL", "首轮开发：确认添加剂采购范围", is_send=1)
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,task_id,to_addr,subject,body_text,status,
                 approval_status,content_hash,created_at,updated_at
               ) VALUES(
                 'EML-T','CUS-TEST','TSK-APPROVAL','buyer@example.com','s','b',
                 'awaiting_approval','awaiting_approval','h',?,?
               )""",
            (db.now_str(), db.now_str()),
        )
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-PAUSE','Paused Co','暂停',?,?)""",
            (db.now_str(), db.now_str()),
        )
        self.conn.commit()
        self.add_task(
            "TSK-PAUSE", "检查客户回复", customer_id="CUS-PAUSE",
        )

        snap = TWS.queue_snapshot(conn=self.conn, now=self.now, limit=100)
        by_id = {x["id"]: x for x in snap["items"]}
        self.assertEqual(by_id["TSK-AUTO"]["queue"], "auto_due")
        self.assertEqual(by_id["TSK-FUTURE"]["queue"], "auto_future")
        self.assertEqual(by_id["TSK-MANUAL"]["queue"], "auto_due")
        self.assertEqual(by_id["TSK-MANUAL-READY"]["queue"], "needs_human")
        self.assertEqual(by_id["TSK-UNKNOWN"]["queue"], "unsupported")
        self.assertEqual(by_id["TSK-APPROVAL"]["queue"], "awaiting_approval")
        self.assertEqual(by_id["TSK-PAUSE"]["queue"], "paused")

    def test_approval_gate_states_are_observable_and_never_reprocessed(self):
        for tid in ("TSK-EMAIL-GATE", "TSK-WA-GATE", "TSK-APPROVED-GATE", "TSK-SCHEDULED-GATE"):
            self.add_task(
                tid, "若无回复，准备一次简短跟进",
                kind="follow_up", due="2026-09-30 12:00:00", is_send=1,
            )
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,task_id,to_addr,subject,body_text,status,
                 approval_status,content_hash,created_at,updated_at
               ) VALUES(
                 'EML-GATE','CUS-TEST','TSK-EMAIL-GATE','buyer@example.com',
                 'Draft','Body','awaiting_approval','awaiting_approval',
                 'email-gate-hash',?,?
               )""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO whatsapp_outbox(
                 id,customer_id,task_id,recipient_name,phone_e164,message,
                 send_at_beijing,mode,status,approval_status,content_hash,
                 created_at,updated_at
               ) VALUES(
                 'WAO-GATE','CUS-TEST','TSK-WA-GATE','Buyer','8613012345678',
                 'Hello','2099-01-01 10:00','auto_send',
                 'awaiting_approval','awaiting_approval','wa-gate-hash',?,?
               )""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,task_id,to_addr,subject,body_text,status,
                 approval_status,content_hash,approved_content_hash,approved_at,
                 created_at,updated_at
               ) VALUES(
                 'EML-APPROVED-GATE','CUS-TEST','TSK-APPROVED-GATE',
                 'buyer@example.com','Approved','Body','approved','approved',
                 'approved-hash','approved-hash',?, ?,?
               )""",
            (now, now, now),
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,task_id,to_addr,subject,body_text,status,
                 approval_status,content_hash,approved_content_hash,approved_at,
                 created_at,updated_at
               ) VALUES(
                 'EML-SCHEDULED-GATE','CUS-TEST','TSK-SCHEDULED-GATE',
                 'buyer@example.com','Scheduled','Body','scheduled','approved',
                 'scheduled-hash','scheduled-hash',?, ?,?
               )""",
            (now, now, now),
        )
        self.conn.commit()

        snap = TWS.queue_snapshot(conn=self.conn, now=self.now, limit=100)
        by_id = {x["id"]: x for x in snap["items"]}
        self.assertEqual(by_id["TSK-EMAIL-GATE"]["queue"], "awaiting_approval")
        self.assertEqual(
            by_id["TSK-EMAIL-GATE"]["approval_gate"]["state"],
            "awaiting_approval",
        )
        self.assertEqual(by_id["TSK-WA-GATE"]["queue"], "awaiting_approval")
        self.assertEqual(
            by_id["TSK-WA-GATE"]["approval_gate"]["channel"], "whatsapp"
        )
        self.assertEqual(
            by_id["TSK-APPROVED-GATE"]["approval_gate"]["state"],
            "approved_waiting_dispatch",
        )
        self.assertEqual(
            by_id["TSK-SCHEDULED-GATE"]["approval_gate"]["state"],
            "in_external_dispatch",
        )

        before = {
            r["id"]: dict(r) for r in self.conn.execute(
                """SELECT id,status,processing_state,claimed_by,lease_until,last_run_id
                   FROM tasks WHERE id LIKE 'TSK-%-GATE' OR id='TSK-WA-GATE'"""
            )
        }
        for mode in ("shadow", "safe_write", "draft"):
            out = TWS.process_batch(10, mode=mode)
            self.assertEqual(out["selected"], 0, (mode, out))
        after = {
            r["id"]: dict(r) for r in self.conn.execute(
                """SELECT id,status,processing_state,claimed_by,lease_until,last_run_id
                   FROM tasks WHERE id LIKE 'TSK-%-GATE' OR id='TSK-WA-GATE'"""
            )
        }
        self.assertEqual(before, after)
        self.assertEqual(
            self.conn.execute(
                """SELECT COUNT(*) FROM email_outbox
                   WHERE task_id IN (
                     'TSK-EMAIL-GATE','TSK-APPROVED-GATE','TSK-SCHEDULED-GATE'
                   )"""
            ).fetchone()[0],
            3,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM whatsapp_outbox WHERE task_id='TSK-WA-GATE'"
            ).fetchone()[0],
            1,
        )

    def test_claim_lease_blocks_other_worker_until_expired(self):
        self.add_task("TSK-LEASE", "内部复核是否出现新项目")
        ok1 = TWS.claim_task(
            self.conn, "TSK-LEASE", worker_id="worker-a", run_id="run-a",
            lease_seconds=300, now=self.now,
        )
        self.assertTrue(ok1)
        self.conn.commit()
        ok2 = TWS.claim_task(
            self.conn, "TSK-LEASE", worker_id="worker-b", run_id="run-b",
            lease_seconds=300, now=self.now + datetime.timedelta(seconds=1),
        )
        self.assertFalse(ok2)
        self.conn.execute(
            "UPDATE tasks SET lease_until='2026-09-30 15:59:00' WHERE id='TSK-LEASE'"
        )
        self.conn.commit()
        ok3 = TWS.claim_task(
            self.conn, "TSK-LEASE", worker_id="worker-b", run_id="run-b",
            lease_seconds=300, now=self.now,
        )
        self.assertTrue(ok3)
        self.conn.commit()
        row = self.conn.execute(
            """SELECT claimed_by,last_run_id,processing_state,lease_until
               FROM tasks WHERE id='TSK-LEASE'"""
        ).fetchone()
        self.assertEqual(row["claimed_by"], "worker-b")
        self.assertEqual(row["last_run_id"], "run-b")
        self.assertEqual(row["processing_state"], "claimed")

    def test_claim_blocks_protected_states_unless_explicit_human_recovery_lane(self):
        for tid, state, due in (
            ("TSK-CLAIM-H", "needs_human", "2026-09-30 10:00:00"),
            ("TSK-CLAIM-F", "loop_frozen", "2026-09-30 10:00:00"),
            ("TSK-CLAIM-A", "awaiting_approval", "2026-09-30 10:00:00"),
            ("TSK-CLAIM-D", "deferred", "2026-10-02 10:00:00"),
        ):
            self.add_task(tid, "test claim invariant", due=due)
            self.conn.execute("UPDATE tasks SET processing_state=? WHERE id=?", (state, tid))
        self.conn.commit()
        at = datetime.datetime(2026, 9, 30, 16, 0, 0)
        self.assertFalse(TWS.claim_task(self.conn, "TSK-CLAIM-H", worker_id="w", run_id="r", now=at))
        self.assertFalse(TWS.claim_task(self.conn, "TSK-CLAIM-F", worker_id="w", run_id="r", now=at))
        self.assertFalse(TWS.claim_task(self.conn, "TSK-CLAIM-A", worker_id="w", run_id="r", now=at))
        self.assertFalse(TWS.claim_task(self.conn, "TSK-CLAIM-D", worker_id="w", run_id="r", now=at))
        self.assertTrue(TWS.claim_task(
            self.conn, "TSK-CLAIM-H", worker_id="recovery", run_id="rr", now=at,
            allow_needs_human_recovery=True,
        ))


    def test_shadow_process_does_not_mutate_business_or_worker_fields(self):
        self.add_task("TSK-SHADOW", "若无回复，准备一次简短跟进")
        before_task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-SHADOW'"
        ).fetchone())
        before_customer = dict(self.conn.execute(
            "SELECT * FROM customers WHERE id='CUS-TEST'"
        ).fetchone())
        out = TWS.process_batch(10, mode="shadow")
        self.assertTrue(out["ok"])
        self.assertEqual(out["mode"], "shadow")
        self.assertEqual(out["summary"]["would_modify_business_data"], 0)
        self.assertEqual(out["summary"]["would_create_draft"], 0)
        self.assertEqual(out["summary"]["would_send"], 0)
        after_task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-SHADOW'"
        ).fetchone())
        after_customer = dict(self.conn.execute(
            "SELECT * FROM customers WHERE id='CUS-TEST'"
        ).fetchone())
        self.assertEqual(before_task, after_task)
        self.assertEqual(before_customer, after_customer)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],
            0,
        )

    def test_unknown_worker_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            TWS.process_batch(1, mode="unsafe_magic")

    def _seed_sent_email(self, task_id, *, outbox_id="EML-SENT", sent_at="2026-09-30 10:00:00"):
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,task_id,to_addr,subject,body_text,status,
                 approval_status,content_hash,created_at,updated_at,sent_at
               ) VALUES(?,?,?,?,?,?,'sent','approved',?,?,?,?)""",
            (
                outbox_id, "CUS-TEST", task_id, "buyer@example.com", "Subject", "Body",
                "hash-" + outbox_id, "2026-09-30 09:55:00", sent_at, sent_at,
            ),
        )
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,subject,created_at
               ) VALUES(?,?,'Email','outbound','开发邮件',?,?,?)""",
            (
                "EVT-" + outbox_id, "CUS-TEST", sent_at, "Subject", sent_at,
            ),
        )
        self.conn.commit()

    def _seed_bounce(
        self, task_id, *, outbox_id="EML-SENT", bounce_id="BNC-TEST",
        recipient="buyer@example.com", fallback_contact_id=None,
        delivery_status="bounced", bounced_at="2026-09-30 10:05:00",
    ):
        event_id = "EVT-" + bounce_id
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,
                 subject,body,bounce_addr,bounce_reason,created_at
               ) VALUES(
                 ?,'CUS-TEST','email','in','退信',?,
                 'System bounce','Permanent delivery failure',?,
                 '5.1.1 mailbox unavailable',?
               )""",
            (event_id, bounced_at, recipient, bounced_at),
        )
        self.conn.execute(
            """UPDATE email_outbox
               SET delivery_status=?,needs_attention=1,last_bounce_at=?,
                   last_bounce_reason='5.1.1 mailbox unavailable'
               WHERE id=?""",
            (delivery_status, bounced_at, outbox_id),
        )
        self.conn.execute(
            """INSERT INTO email_bounces(
                 id,imap_folder,imap_uidvalidity,imap_uid,recipient,
                 bounced_at,outbox_id,customer_id,event_id,fallback_contact_id,
                 match_status,created_at,updated_at
               ) VALUES(
                 ?,'INBOX','1',?,?,?,?,'CUS-TEST',?,?,'applied',?,?
               )""",
            (
                bounce_id, bounce_id, recipient, bounced_at, outbox_id,
                event_id, fallback_contact_id, bounced_at, bounced_at,
            ),
        )
        self.conn.commit()

    def test_context_loader_reads_reply_bounce_wa_ai_and_fixed_fact_order(self):
        self.add_task("TSK-CTX", "若无回复，准备一次简短跟进", kind="follow_up")
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 10:05:00',
                                updated_at='2026-09-30 10:05:00'
               WHERE id='TSK-CTX'"""
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,whatsapp,is_primary,is_do_not_send,verified_at
               ) VALUES('CON-CTX','CUS-TEST','Buyer','buyer@example.com','+821012345678',1,0,
                        '2026-09-30 10:30:00')"""
        )
        self.conn.commit()
        self._seed_sent_email("TSK-CTX")
        self.conn.execute(
            """INSERT INTO email_inbound(
                 id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,
                 from_addr,subject,body_text,received_at_bj,kind,match_status,
                 customer_id,contact_id,outbox_id,task_id,created_at,updated_at
               ) VALUES(
                 'IN-CTX','INBOX','1','101','<reply@example>','reply@example',
                 'buyer@example.com','Re: Subject','Interested','2026-09-30 11:00:00',
                 'reply','applied','CUS-TEST','CON-CTX','EML-SENT','TSK-CTX',
                 '2026-09-30 11:00:00','2026-09-30 11:00:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO email_bounces(
                 id,imap_folder,imap_uidvalidity,imap_uid,recipient,action,status_code,
                 diagnostic,bounced_at,outbox_id,customer_id,contact_id,match_status,
                 created_at,updated_at
               ) VALUES(
                 'BOU-CTX','INBOX','1','102','buyer@example.com','failed','5.1.1',
                 'test bounce','2026-09-30 10:30:00','EML-SENT','CUS-TEST','CON-CTX',
                 'applied','2026-09-30 10:30:00','2026-09-30 10:30:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO whatsapp_outbox(
                 id,customer_id,contact_id,task_id,recipient_name,phone_e164,message,
                 send_at_beijing,mode,status,approval_status,content_hash,
                 extension_status,executed_at,created_at,updated_at
               ) VALUES(
                 'WAO-CTX','CUS-TEST','CON-CTX','TSK-CTX','Buyer','+821012345678','Hello',
                 '2026-09-30 09:00:00','auto_send','sent','approved','wa-hash',
                 'sent','2026-09-30 09:00:00','2026-09-30 08:50:00','2026-09-30 09:00:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO whatsapp_inbound(
                 id,phone_e164,message_key,direction,timestamp_text,message_type,body,
                 match_status,customer_id,contact_id,created_at,updated_at
               ) VALUES(
                 'WAI-CTX','+821012345678','msg-1','inbound','2026-09-30 10:50:00','text',
                 'WA reply','applied','CUS-TEST','CON-CTX',
                 '2026-09-30 10:50:00','2026-09-30 10:50:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO email_reply_analysis(
                 id,inbound_id,customer_id,provider,prompt_version,input_hash,status,
                 summary,created_at,updated_at,analyzed_at
               ) VALUES(
                 'ERA-CTX','IN-CTX','CUS-TEST','test','v1','ih','analyzed',
                 'reply analyzed','2026-09-30 11:01:00','2026-09-30 11:01:00',
                 '2026-09-30 11:01:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,task_id,to_addr,subject,body_text,status,
                 approval_status,content_hash,created_at,updated_at
               ) VALUES(
                 'EML-DRAFT','CUS-TEST','TSK-CTX','buyer@example.com','Draft','Draft body',
                 'awaiting_approval','awaiting_approval','draft-hash',
                 '2026-09-30 11:02:00','2026-09-30 11:02:00'
               )"""
        )
        self.conn.commit()

        context = TWS.load_task_context(self.conn, "TSK-CTX")
        facts = TWS.evaluate_task_facts(context)
        self.assertEqual(context["latest_sent_email"]["id"], "EML-SENT")
        self.assertEqual(context["latest_inbound_email"]["id"], "IN-CTX")
        self.assertEqual(context["latest_sent_whatsapp"]["id"], "WAO-CTX")
        self.assertEqual(context["latest_inbound_whatsapp"]["id"], "WAI-CTX")
        self.assertEqual(context["latest_bounce"]["id"], "BOU-CTX")
        self.assertEqual(context["latest_email_ai"]["id"], "ERA-CTX")
        self.assertEqual(
            [x["name"] for x in facts["decision_order"]],
            [
                "reply_exists", "bounce_exists", "sent_exists", "new_contact_exists",
                "new_source_evidence_exists", "new_opportunity_exists",
                "new_user_input_exists", "new_timeline_event_exists",
                "new_draft_exists", "awaiting_approval", "max_attempts_reached",
                "should_pause", "may_prepare_draft",
            ],
        )
        self.assertTrue(facts["reply_exists"])
        self.assertTrue(facts["bounce_exists"])
        self.assertTrue(facts["new_contact_exists"])
        self.assertTrue(facts["new_draft_exists"])
        self.assertTrue(facts["awaiting_approval"])
        self.assertEqual(facts["primary_branch"], "reply")
        self.assertFalse(facts["may_prepare_draft"])

    def test_fact_engine_chooses_bounce_before_no_reply(self):
        self.add_task("TSK-BOUNCE", "若无回复，准备一次简短跟进", kind="follow_up")
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 10:05:00',
                                updated_at='2026-09-30 10:05:00'
               WHERE id='TSK-BOUNCE'"""
        )
        self.conn.commit()
        self._seed_sent_email("TSK-BOUNCE", outbox_id="EML-B")
        self.conn.execute(
            """INSERT INTO email_bounces(
                 id,imap_folder,imap_uidvalidity,imap_uid,recipient,action,status_code,
                 diagnostic,bounced_at,outbox_id,customer_id,match_status,created_at,updated_at
               ) VALUES(
                 'BOU-B','INBOX','1','202','buyer@example.com','failed','5.1.1',
                 'mailbox not found','2026-09-30 10:30:00','EML-B','CUS-TEST',
                 'applied','2026-09-30 10:30:00','2026-09-30 10:30:00'
               )"""
        )
        self.conn.commit()
        facts = TWS.evaluate_task_facts(TWS.load_task_context(self.conn, "TSK-BOUNCE"))
        self.assertFalse(facts["reply_exists"])
        self.assertTrue(facts["bounce_exists"])
        self.assertEqual(facts["primary_branch"], "bounce")
        self.assertFalse(facts["may_prepare_draft"])

    def test_fact_engine_recognizes_clean_no_reply(self):
        self.add_task("TSK-NOREPLY", "若无回复，准备一次简短跟进", kind="follow_up")
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 10:05:00',
                                updated_at='2026-09-30 10:05:00'
               WHERE id='TSK-NOREPLY'"""
        )
        self.conn.commit()
        self._seed_sent_email("TSK-NOREPLY", outbox_id="EML-N")
        facts = TWS.evaluate_task_facts(TWS.load_task_context(self.conn, "TSK-NOREPLY"))
        self.assertFalse(facts["reply_exists"])
        self.assertFalse(facts["bounce_exists"])
        self.assertTrue(facts["sent_exists"])
        self.assertEqual(facts["primary_branch"], "no_reply")
        self.assertTrue(facts["may_prepare_draft"])

    def test_fact_engine_fails_closed_when_waiting_task_has_no_sent_evidence(self):
        self.add_task("TSK-NOSENT", "等待客户回复后再判断", kind="waiting")
        facts = TWS.evaluate_task_facts(TWS.load_task_context(self.conn, "TSK-NOSENT"))
        self.assertFalse(facts["sent_exists"])
        self.assertTrue(facts["sent_state_missing"])
        self.assertEqual(facts["primary_branch"], "sent_state_missing")
        self.assertFalse(facts["may_prepare_draft"])

    def test_first_touch_with_real_sent_evidence_cannot_prepare_duplicate_first_touch(self):
        self.add_task("TSK-FIRST-SENT", "按顺序发送；邮件未回复后再WhatsApp/备用渠道")
        self._seed_sent_email("TSK-FIRST-SENT", outbox_id="EML-FIRST")
        facts = TWS.evaluate_task_facts(
            TWS.load_task_context(self.conn, "TSK-FIRST-SENT")
        )
        self.assertTrue(facts["sent_exists"])
        self.assertEqual(facts["primary_branch"], "already_sent")
        self.assertFalse(facts["may_prepare_draft"])

    def test_legacy_first_touch_is_superseded_by_later_customer_outbound(self):
        self.add_task(
            "TSK-FIRST-OLD",
            "按顺序发送；邮件未回复后再WhatsApp/备用渠道",
            due="2026-09-14 00:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-12 10:00:00',
                                updated_at='2026-09-12 10:00:00'
               WHERE id='TSK-FIRST-OLD'"""
        )
        self.conn.commit()
        self.add_task(
            "TSK-OTHER", "内部记录：后续实际触达", due="2026-09-23 10:00:00"
        )
        self._seed_sent_email(
            "TSK-OTHER", outbox_id="EML-LATER", sent_at="2026-09-23 10:00:00"
        )
        facts = TWS.evaluate_task_facts(
            TWS.load_task_context(self.conn, "TSK-FIRST-OLD")
        )
        self.assertTrue(facts["sent_exists"])
        self.assertEqual(
            facts["sent_evidence_source"], "customer_outbound_after_first_touch_task"
        )
        self.assertEqual(facts["primary_branch"], "already_sent")
        self.assertFalse(facts["may_prepare_draft"])

    def test_manual_action_outweighs_no_reply_note(self):
        result = TWS.classify_task({
            "id": "T-MANUAL",
            "action": "通过LinkedIn联系采购负责人",
            "note": "若无回复则降低频率；检查退信",
            "kind": "waiting",
            "is_send": 0,
        })
        self.assertEqual(result["inferred_task_type"], "linkedin_manual")

    def test_internal_reply_bounce_review_is_not_bounce_recovery(self):
        result = TWS.classify_task({
            "id": "T-REVIEW",
            "action": "内部复核客户是否有人工回复/退信",
            "note": "",
            "kind": "waiting",
            "is_send": 0,
        })
        self.assertEqual(result["inferred_task_type"], "internal_review")

    def _plan_for(self, task_id):
        context = TWS.load_task_context(self.conn, task_id)
        classification = TWS.classify_task(context["task"])
        facts = TWS.evaluate_task_facts(context, classification)
        return TWS.plan_task_action(context, classification, facts)

    def test_shadow_planner_routes_reply_and_never_sends(self):
        self.add_task("TSK-PLAN-REPLY", "若无回复，准备一次简短跟进", kind="follow_up")
        self._seed_sent_email("TSK-PLAN-REPLY", outbox_id="EML-PLAN-R")
        self.conn.execute(
            """INSERT INTO email_inbound(
                 id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,
                 from_addr,subject,body_text,received_at_bj,kind,match_status,
                 customer_id,outbox_id,task_id,created_at,updated_at
               ) VALUES(
                 'IN-PLAN-R','INBOX','1','301','<plan-r>','plan-r',
                 'buyer@example.com','Re: Subject','Interested','2026-09-30 11:00:00',
                 'reply','applied','CUS-TEST','EML-PLAN-R','TSK-PLAN-REPLY',
                 '2026-09-30 11:00:00','2026-09-30 11:00:00'
               )"""
        )
        self.conn.commit()
        plan = self._plan_for("TSK-PLAN-REPLY")
        self.assertEqual(plan["action"], "would_close_wait_and_route_reply")
        self.assertTrue(plan["terminal_for_task"])
        self.assertFalse(plan["creates_external_send"])
        self.assertFalse(plan["approves_external_send"])
        self.assertFalse(plan["schedules_external_send"])

    def test_reply_review_task_with_reply_stays_open_for_reply_workflow(self):
        self.add_task(
            "TSK-REPLY-REVIEW",
            "处理客户新回复（Email）：Need quotation",
            kind="action",
        )
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,
                 subject,body,created_at
               ) VALUES(
                 'EVT-REPLY-REVIEW','CUS-TEST','Email','in','客户回复',
                 '2026-09-30 11:00:00','Re: inquiry','Need quotation',
                 '2026-09-30 11:00:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO email_inbound(
                 id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,
                 from_addr,subject,body_text,received_at_bj,kind,match_status,
                 customer_id,event_id,task_id,created_at,updated_at
               ) VALUES(
                 'IN-REPLY-REVIEW','INBOX','1','401','<rr>','rr',
                 'buyer@example.com','Re: inquiry','Need quotation',
                 '2026-09-30 11:00:00','reply','applied','CUS-TEST',
                 'EVT-REPLY-REVIEW','TSK-REPLY-REVIEW',
                 '2026-09-30 11:00:00','2026-09-30 11:00:00'
               )"""
        )
        self.conn.commit()
        context = TWS.load_task_context(self.conn, "TSK-REPLY-REVIEW")
        classification = TWS.classify_task(context["task"])
        facts = TWS.evaluate_task_facts(context, classification)
        plan = TWS.plan_task_action(context, classification, facts)
        self.assertEqual(context["latest_reply_event"]["id"], "EVT-REPLY-REVIEW")
        self.assertEqual(classification["inferred_task_type"], "reply_review")
        self.assertEqual(facts["primary_branch"], "reply")
        self.assertEqual(plan["action"], "would_route_reply_workflow")
        self.assertFalse(plan["terminal_for_task"])

    def test_shadow_planner_one_followup_precedes_later_low_frequency_branch(self):
        self.add_task(
            "TSK-PLAN-FUP",
            "若无回复，仅做一次简短转介确认，不重复产品列表；再无回应则降低频率并暂停",
            kind="follow_up",
        )
        self._seed_sent_email("TSK-PLAN-FUP", outbox_id="EML-PLAN-F")
        plan = self._plan_for("TSK-PLAN-FUP")
        self.assertEqual(plan["action"], "would_prepare_followup_draft")
        self.assertTrue(plan["requires_provider"])
        self.assertFalse(plan["terminal_for_task"])

    def test_shadow_planner_terminal_no_reply_pauses_instead_of_drafting(self):
        self.add_task(
            "TSK-PLAN-PAUSE",
            "若无回复则暂停，不再通过info邮箱或WhatsApp重复相同提议",
            kind="follow_up",
        )
        self._seed_sent_email("TSK-PLAN-PAUSE", outbox_id="EML-PLAN-P")
        plan = self._plan_for("TSK-PLAN-PAUSE")
        self.assertEqual(plan["action"], "would_pause_or_low_frequency")
        self.assertTrue(plan["terminal_for_task"])
        self.assertFalse(plan["requires_provider"])

    def test_shadow_planner_manual_whatsapp_stays_manual(self):
        self.add_task(
            "TSK-PLAN-WA",
            "观察邮件回复；未回复后再由用户手动发送WhatsApp或使用备用渠道",
            kind="waiting",
        )
        self._seed_sent_email("TSK-PLAN-WA", outbox_id="EML-PLAN-W")
        plan = self._plan_for("TSK-PLAN-WA")
        self.assertEqual(plan["action"], "would_require_manual_channel")
        self.assertTrue(plan["requires_human"])

    def test_shadow_planner_sent_state_missing_is_fail_closed(self):
        self.add_task(
            "TSK-PLAN-NOSENT", "若无回复，准备一次简短跟进", kind="follow_up"
        )
        plan = self._plan_for("TSK-PLAN-NOSENT")
        self.assertEqual(plan["action"], "would_block_sent_state_uncertain")
        self.assertTrue(plan["requires_human"])
        self.assertFalse(plan["requires_provider"])

    def test_waiting_reply_infers_latest_transport_confirmed_email_before_task(self):
        self.add_task("TSK-PRIOR-SEND", "首轮邮件开发", kind="action")
        self._seed_sent_email(
            "TSK-PRIOR-SEND", outbox_id="EML-PRIOR-SEND",
            sent_at="2026-09-30 10:00:00",
        )
        self.add_task(
            "TSK-WAIT-INFER",
            "复核首封邮件回复；如仍无回复，评估一次有新增价值的跟进",
            kind="waiting",
            due="2026-10-01 15:00:00",
        )
        context = TWS.load_task_context(self.conn, "TSK-WAIT-INFER")
        classification = TWS.classify_task(context["task"])
        facts = TWS.evaluate_task_facts(context, classification)
        plan = TWS.plan_task_action(context, classification, facts)
        self.assertTrue(facts["sent_exists"])
        self.assertFalse(facts["sent_state_missing"])
        self.assertEqual(facts["inferred_prior_email_id"], "EML-PRIOR-SEND")
        self.assertEqual(
            facts["sent_evidence_source"],
            "latest_confirmed_email_before_wait_task",
        )
        self.assertNotEqual(plan["action"], "would_block_sent_state_uncertain")

    def test_waiting_reply_detects_reply_after_inferred_prior_email(self):
        self.add_task("TSK-PRIOR-SEND-R", "首轮邮件开发", kind="action")
        self._seed_sent_email(
            "TSK-PRIOR-SEND-R", outbox_id="EML-PRIOR-SEND-R",
            sent_at="2026-09-30 10:00:00",
        )
        self.add_task(
            "TSK-WAIT-INFER-R", "等待客户回复后再判断", kind="waiting",
            due="2026-10-01 15:00:00",
        )
        self.conn.execute(
            """INSERT INTO email_inbound(
                 id,imap_folder,imap_uidvalidity,imap_uid,from_addr,subject,body_text,
                 received_at_bj,kind,match_status,customer_id,created_at,updated_at)
               VALUES(
                 'IN-INFER-R','INBOX','1','901','buyer@example.com','Re: Subject','Interested',
                 '2026-09-30 11:00:00','reply','applied','CUS-TEST',
                 '2026-09-30 11:00:00','2026-09-30 11:00:00')"""
        )
        self.conn.commit()
        context = TWS.load_task_context(self.conn, "TSK-WAIT-INFER-R")
        classification = TWS.classify_task(context["task"])
        facts = TWS.evaluate_task_facts(context, classification)
        self.assertTrue(facts["sent_exists"])
        self.assertTrue(facts["reply_exists"])
        self.assertEqual(facts["primary_branch"], "reply")

    def test_safe_write_auto_queries_email_mcp_and_repairs_confirmed_sent(self):
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,approved_content_hash,approved_at,created_at,updated_at,error)
               VALUES(
                 'EML-PROBE-SENT','CUS-TEST','buyer@example.com','Prior','Body','failed','approved',
                 'probe-sent-hash','probe-sent-hash','2026-09-29 09:00:00',
                 '2026-09-29 09:00:00','2026-09-29 09:05:00','transport timeout')"""
        )
        self.add_task(
            "TSK-PROBE-SENT", "等待首封邮件回复后再判断", kind="waiting",
            due="2026-09-30 12:00:00",
        )
        old_job = TWS.EMC.job
        TWS.EMC.job = lambda ref: {
            "external_id":"EML-PROBE-SENT","status":"sent","request_hash":"probe-sent-hash",
            "smtp_message_id":"<probe-sent@example>","smtp_status":"sent","archive_status":"archived",
            "sent_at":"2026-09-29 09:01:00","recipient_results":[{"address":"buyer@example.com","status":"accepted"}],
        }
        try:
            out = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.EMC.job = old_job
        result = out["items"][0]["safe_write"]
        self.assertEqual(result["action"], "auto_verified_prior_send")
        self.assertEqual(result["transport_probe"]["conclusion"], "confirmed_sent")
        task = self.conn.execute(
            "SELECT processing_state,sent_event_id FROM tasks WHERE id='TSK-PROBE-SENT'"
        ).fetchone()
        self.assertEqual(task["processing_state"], "idle")
        self.assertTrue(task["sent_event_id"])
        self.assertEqual(
            self.conn.execute("SELECT status FROM email_outbox WHERE id='EML-PROBE-SENT'").fetchone()[0],
            "sent",
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM crm_notifications WHERE dedupe_key='task-worker-sent-state:TSK-PROBE-SENT' AND is_resolved=0").fetchone()[0],
            0,
        )

    def test_safe_write_email_mcp_confirmed_not_sent_skips_manual_fact_check(self):
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,approved_content_hash,approved_at,created_at,updated_at,error)
               VALUES(
                 'EML-PROBE-NOT','CUS-TEST','buyer@example.com','Prior','Body','failed','approved',
                 'probe-not-hash','probe-not-hash','2026-09-29 09:00:00',
                 '2026-09-29 09:00:00','2026-09-29 09:05:00','never accepted')"""
        )
        self.add_task(
            "TSK-PROBE-NOT", "等待首封邮件回复后再判断", kind="waiting",
            due="2026-09-30 12:00:00",
        )
        old_job = TWS.EMC.job
        TWS.EMC.job = lambda ref: {"external_id":"EML-PROBE-NOT","status":"not_found"}
        try:
            out = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.EMC.job = old_job
        result = out["items"][0]["safe_write"]
        self.assertEqual(result["action"], "confirmed_not_sent_needs_reschedule_decision")
        self.assertEqual(result["transport_probe"]["conclusion"], "confirmed_not_sent")
        notice = self.conn.execute(
            "SELECT title,body FROM crm_notifications WHERE dedupe_key='task-worker-sent-state:TSK-PROBE-NOT'"
        ).fetchone()
        self.assertIn("已确认历史消息未发送", notice["title"])
        self.assertIn("无需人工核验发送事实", notice["body"])

    def test_safe_write_auto_queries_wa_scheduler_and_repairs_confirmed_sent(self):
        self.conn.execute(
            """INSERT INTO whatsapp_outbox(
                 id,customer_id,contact_id,recipient_name,phone_e164,message,status,approval_status,
                 content_hash,approved_content_hash,approved_at,bridge_task_id,bridge_request_hash,
                 send_at_beijing,created_at,updated_at,error)
               VALUES(
                 'WAO-PROBE-SENT','CUS-TEST',NULL,'Buyer','15550001111','Hello','failed','approved',
                 'wa-probe-hash','wa-probe-hash','2026-09-29 09:00:00','bridge-probe','wa-probe-hash',
                 '2026-09-29 09:00','2026-09-29 08:55:00','2026-09-29 09:05:00','extension unknown')"""
        )
        self.add_task(
            "TSK-PROBE-WA", "等待 WhatsApp 回复后再判断", kind="waiting",
            due="2026-09-30 12:00:00",
        )
        old_remote = TWS.WSC.task_by_external
        TWS.WSC.task_by_external = lambda ref: {
            "id":"bridge-probe","external_id":"WAO-PROBE-SENT","state":"done",
            "extension_status":"sent","executed_at":1790653200000,
        }
        try:
            out = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.WSC.task_by_external = old_remote
        result = out["items"][0]["safe_write"]
        self.assertEqual(result["action"], "auto_verified_prior_send")
        self.assertEqual(result["transport_probe"]["kind"], "whatsapp")
        self.assertEqual(
            self.conn.execute("SELECT status FROM whatsapp_outbox WHERE id='WAO-PROBE-SENT'").fetchone()[0],
            "sent",
        )

    def test_safe_write_sent_state_missing_moves_waiting_task_to_needs_human_once(self):
        self.add_task(
            "TSK-SAFE-NOSENT",
            "等待客户回复后再判断",
            kind="waiting",
            due="2026-09-30 12:00:00",
        )
        email_before = self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox"
        ).fetchone()[0]
        wa_before = self.conn.execute(
            "SELECT COUNT(*) FROM whatsapp_outbox"
        ).fetchone()[0]

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 1)
        result = out["items"][0]["safe_write"]
        self.assertEqual(result["action"], "gated_sent_state_uncertain")
        task = self.conn.execute(
            """SELECT status,processing_state,claimed_by,lease_until
               FROM tasks WHERE id='TSK-SAFE-NOSENT'"""
        ).fetchone()
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["processing_state"], "needs_human")
        self.assertIsNone(task["claimed_by"])
        self.assertIsNone(task["lease_until"])

        notice = self.conn.execute(
            """SELECT * FROM crm_notifications
               WHERE dedupe_key='task-worker-sent-state:TSK-SAFE-NOSENT'"""
        ).fetchone()
        self.assertIsNotNone(notice)
        self.assertEqual(notice["kind"], "task_worker_gap")
        self.assertEqual(notice["severity"], "warning")
        self.assertEqual(notice["occurrence_count"], 1)
        self.assertEqual(notice["is_resolved"], 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            email_before,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],
            wa_before,
        )

        snap = TWS.queue_snapshot(conn=self.conn, now=self.now, limit=100)
        by_id = {x["id"]: x for x in snap["items"]}
        self.assertEqual(by_id["TSK-SAFE-NOSENT"]["queue"], "needs_human")
        second = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(second["selected"], 0)
        notice2 = self.conn.execute(
            """SELECT occurrence_count FROM crm_notifications
               WHERE dedupe_key='task-worker-sent-state:TSK-SAFE-NOSENT'"""
        ).fetchone()
        self.assertEqual(notice2["occurrence_count"], 1)

    def test_cadence_missing_sent_state_stays_automatic_and_retries_later(self):
        self.add_task(
            "TSK-CAD-NOSENT",
            "第14-21天跟进：仅在有匹配价值时提供资料",
            note=(
                "【系统节奏任务 customer-cadence-v2】第14-21天 节点。\n"
                "到期时先由 Worker 核验真实回复、退信、现有草稿/排程和新增证据。"
            ),
            kind="follow_up", due="2026-09-30 12:00:00", is_send=1,
        )
        self.set_structured(
            "TSK-CAD-NOSENT", "no_reply_followup",
            {
                "on_reply": "analyze_reply",
                "on_no_reply": "prepare_followup",
                "on_bounce": "disable_bounced_contact",
                "after_max_attempts": "low_frequency",
                "channel": "email",
                "allow_channel_switch": False,
                "requires_approval": True,
            },
            auto_policy="prepare_followup", max_attempts=4,
        )
        email_before = self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0]
        wa_before = self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0]

        out = TWS.process_batch(1, mode="safe_write")
        result = out["items"][0]["safe_write"]
        self.assertEqual(result["action"], "cadence_sent_state_retry_deferred")
        self.assertEqual(result["retry_attempt"], 1)
        task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-CAD-NOSENT'"
        ).fetchone())
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["processing_state"], "idle")
        self.assertEqual(task["next_worker_at"], "2026-10-01 16:00:00")
        self.assertIn("【周期实发核验待重试】第1次", task["note"])
        snap = TWS.queue_snapshot(conn=self.conn, now=self.now, limit=100)
        by_id = {x["id"]: x for x in snap["items"]}
        self.assertEqual(by_id["TSK-CAD-NOSENT"]["queue"], "auto_future")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], email_before)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], wa_before)
        notice = self.conn.execute(
            "SELECT * FROM crm_notifications WHERE dedupe_key='task-worker-sent-state:TSK-CAD-NOSENT'"
        ).fetchone()
        self.assertTrue(notice is None or int(notice["is_resolved"] or 0) == 1)

    def test_cadence_sent_history_search_auto_confirms_old_email(self):
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,email,is_primary,is_fallback,is_do_not_send)
               VALUES('CON-CAD-HIST','CUS-TEST','Buyer','buyer@example.com',1,0,0)"""
        )
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,
                 subject,body,source,created_at
               ) VALUES(
                 'EVT-CAD-HIST','CUS-TEST','CON-CAD-HIST','email','out','跟进',
                 '2026-09-15 15:00:00','legacy planned follow-up','body','预约发送自动登记',
                 '2026-09-15 15:00:00'
               )"""
        )
        self.add_task(
            "TSK-CAD-HIST",
            "第14-21天跟进：仅在有匹配价值时提供资料",
            note="【系统节奏任务 customer-cadence-v2】第14-21天 节点。",
            kind="follow_up", due="2026-09-30 12:00:00", is_send=1,
        )
        self.set_structured(
            "TSK-CAD-HIST", "no_reply_followup",
            {
                "on_reply": "analyze_reply", "on_no_reply": "prepare_followup",
                "after_max_attempts": "low_frequency", "channel": "email",
                "allow_channel_switch": False, "requires_approval": True,
            },
            auto_policy="prepare_followup", max_attempts=4,
        )
        self.conn.execute(
            "UPDATE tasks SET source_event_id='EVT-CAD-HIST' WHERE id='TSK-CAD-HIST'"
        )
        self.conn.commit()
        old_search = TWS.EMC.history_search
        TWS.EMC.history_search = lambda **kwargs: {
            "ok": True, "status": "history_search", "items": [{
                "uid": "77", "folder": "Sent", "date": "2026-09-15",
                "to": ["buyer@example.com"], "from": ["alexli@luokechem.com"],
                "subject": "Follow-up", "message_id": "<cad-hist@luokechem.com>",
            }],
        }
        try:
            out = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.EMC.history_search = old_search
        result = out["items"][0]["safe_write"]
        self.assertEqual(result["action"], "auto_verified_prior_send_history")
        event = self.conn.execute(
            "SELECT message_id,outcome FROM events WHERE id='EVT-CAD-HIST'"
        ).fetchone()
        self.assertEqual(event["message_id"], "<cad-hist@luokechem.com>")
        self.assertIn("已发送", event["outcome"])
        task = self.conn.execute(
            "SELECT processing_state,sent_event_id FROM tasks WHERE id='TSK-CAD-HIST'"
        ).fetchone()
        self.assertEqual(task["processing_state"], "idle")
        self.assertEqual(task["sent_event_id"], "EVT-CAD-HIST")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)

    def test_cadence_old_human_sent_gate_is_automatically_reopened(self):
        self.add_task(
            "TSK-CAD-GATE",
            "第14-21天跟进：仅在有匹配价值时提供资料",
            note=(
                "【系统节奏任务 customer-cadence-v2】第14-21天 节点。\n"
                "【自动核验仍不确定】旧门禁"
            ),
            kind="follow_up", due="2026-09-30 12:00:00", is_send=1,
        )
        self.set_structured(
            "TSK-CAD-GATE", "no_reply_followup",
            {
                "on_reply": "analyze_reply",
                "on_no_reply": "prepare_followup",
                "after_max_attempts": "low_frequency",
                "channel": "email",
                "allow_channel_switch": False,
                "requires_approval": True,
            },
            auto_policy="prepare_followup", max_attempts=4,
        )
        self.conn.execute(
            "UPDATE tasks SET processing_state='needs_human' WHERE id='TSK-CAD-GATE'"
        )
        import notification_service as NS
        NS.upsert_notification(
            self.conn,
            dedupe_key="task-worker-sent-state:TSK-CAD-GATE",
            kind="task_worker_gap", severity="warning", title="旧门禁", body="旧门禁",
            customer_id="CUS-TEST",
        )
        self.conn.commit()

        out = TWS.reconcile_sent_state_gates(self.conn)
        self.assertIn("TSK-CAD-GATE", {x["task_id"] for x in out["recovered"]})
        task = self.conn.execute(
            "SELECT processing_state,next_worker_at FROM tasks WHERE id='TSK-CAD-GATE'"
        ).fetchone()
        self.assertEqual(task["processing_state"], "idle")
        self.assertIsNone(task["next_worker_at"])
        notice = self.conn.execute(
            "SELECT is_resolved FROM crm_notifications WHERE dedupe_key='task-worker-sent-state:TSK-CAD-GATE'"
        ).fetchone()
        self.assertEqual(int(notice["is_resolved"]), 1)

    def test_safe_write_waiting_reply_channel_research_reuses_research_handler(self):
        self.add_task(
            "TSK-SAFE-WAIT-RESEARCH",
            "等待中国区负责人转介；未回复再核验WhatsApp或官网表单",
            kind="waiting",
            due="2026-09-30 12:00:00",
        )
        self._seed_sent_email(
            "TSK-SAFE-WAIT-RESEARCH",
            outbox_id="EML-WAIT-RESEARCH",
            sent_at="2026-09-30 09:00:00",
        )
        original = TWS.CRS.research_customer_contacts
        TWS.CRS.research_customer_contacts = lambda conn, customer_id: {
            "ok": True,
            "status": "no_contact_found",
            "created_count": 0,
            "existing_count": 0,
            "conflict_count": 0,
            "created": [],
        }
        try:
            out = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.CRS.research_customer_contacts = original

        self.assertEqual(out["summary"]["safe_writes_executed"], 1)
        item = out["items"][0]
        self.assertEqual(
            item["planned_action"]["action"],
            "would_research_channel_or_contact",
        )
        self.assertEqual(
            item["safe_write"]["action"],
            "rescheduled_contact_research",
        )
        task = self.conn.execute(
            """SELECT status,processing_state,due_date,note
               FROM tasks WHERE id='TSK-SAFE-WAIT-RESEARCH'"""
        ).fetchone()
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["processing_state"], "idle")
        self.assertTrue(task["due_date"].startswith("2026-10-01"))
        self.assertIn("Agent联系人研究", task["note"])

    def test_shadow_planner_internal_review_can_terminally_pause(self):
        self.add_task(
            "TSK-PLAN-REVIEW",
            "内部复核是否有人工回复/退信；仍无回复则转暂停/低频，不再主动触达",
            kind="waiting",
        )
        self._seed_sent_email("TSK-PLAN-REVIEW", outbox_id="EML-PLAN-I")
        plan = self._plan_for("TSK-PLAN-REVIEW")
        self.assertEqual(plan["action"], "would_review_then_pause_or_low_frequency")
        self.assertTrue(plan["terminal_for_task"])

    def test_safe_write_closes_superseded_first_touch_and_persists_audit(self):
        self.add_task(
            "TSK-SAFE-FIRST",
            "按顺序发送；邮件未回复后再WhatsApp/备用渠道",
            due="2026-09-14 00:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-12 10:00:00',
                                updated_at='2026-09-12 10:00:00'
               WHERE id='TSK-SAFE-FIRST'"""
        )
        self.add_task(
            "TSK-SAFE-OTHER", "内部记录：后续实际触达",
            due="2099-01-01 00:00:00",
        )
        self._seed_sent_email(
            "TSK-SAFE-OTHER", outbox_id="EML-SAFE-LATER",
            sent_at="2026-09-23 10:00:00",
        )
        email_before = self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox"
        ).fetchone()[0]
        wa_before = self.conn.execute(
            "SELECT COUNT(*) FROM whatsapp_outbox"
        ).fetchone()[0]

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["mode"], "safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 1)
        row = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-SAFE-FIRST'"
        ).fetchone())
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["processing_state"], "done")
        self.assertEqual(row["inferred_task_type"], "first_touch")
        self.assertEqual(row["inference_rule_version"], TWS.RULE_VERSION)
        self.assertIsNone(row["rule_version"])
        self.assertTrue(row["inference_source"])
        self.assertIsNotNone(row["inference_confidence"])
        self.assertIsNone(row["claimed_by"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            email_before,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],
            wa_before,
        )
        audit = self.conn.execute(
            """SELECT * FROM change_log
               WHERE entity='tasks' AND entity_id='TSK-SAFE-FIRST'
                 AND field='status' AND actor='task_worker'
               ORDER BY id DESC LIMIT 1"""
        ).fetchone()
        self.assertIsNotNone(audit)
        self.assertEqual(audit["worker_run_id"], out["run_id"])
        evidence = json.loads(audit["evidence_json"])
        self.assertEqual(evidence["task_id"], "TSK-SAFE-FIRST")
        self.assertEqual(
            evidence["planned_action"], "would_close_superseded_first_touch"
        )
        self.assertEqual(evidence["task_type"], "first_touch")
        self.assertEqual(
            evidence["context_refs"]["task_id"], "TSK-SAFE-FIRST"
        )

        second = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(second["summary"]["safe_writes_executed"], 0)

    def test_safe_write_closes_invalidated_no_reply_and_creates_internal_reply_review(self):
        self.add_task(
            "TSK-SAFE-REPLY",
            "若无回复，仅做一次简短转介确认",
            kind="follow_up",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 09:05:00',
                                updated_at='2026-09-30 09:05:00'
               WHERE id='TSK-SAFE-REPLY'"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-SAFE-REPLY", outbox_id="EML-SAFE-REPLY",
            sent_at="2026-09-30 09:00:00",
        )
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,
                 subject,body,created_at
               ) VALUES(
                 'EVT-SAFE-REPLY','CUS-TEST','Email','in','客户回复',
                 '2026-09-30 11:00:00','Re: Subject','Please send TDS',
                 '2026-09-30 11:00:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO email_inbound(
                 id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,
                 from_addr,subject,body_text,received_at_bj,kind,match_status,
                 customer_id,event_id,outbox_id,task_id,created_at,updated_at
               ) VALUES(
                 'IN-SAFE-REPLY','INBOX','1','501','<safe-reply>','safe-reply',
                 'buyer@example.com','Re: Subject','Please send TDS',
                 '2026-09-30 11:00:00','reply','applied','CUS-TEST',
                 'EVT-SAFE-REPLY','EML-SAFE-REPLY','TSK-SAFE-REPLY',
                 '2026-09-30 11:00:00','2026-09-30 11:00:00'
               )"""
        )
        TWS.NS.upsert_notification(
            self.conn,
            dedupe_key="reply-running-followup:TSK-SAFE-REPLY:EVT-SAFE-REPLY",
            kind="reply_running_followup",
            severity="warning",
            title="客户已回复，但无回复跟进仍在排程",
            customer_id="CUS-TEST",
        )
        TWS.NS.upsert_notification(
            self.conn,
            dedupe_key="email-bounce:BOU-KEEP",
            kind="email_bounce",
            severity="error",
            title="unrelated bounce",
            customer_id="CUS-TEST",
        )
        self.conn.commit()
        self.conn.commit()
        email_before = self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox"
        ).fetchone()[0]

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 1)
        old = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-SAFE-REPLY'"
        ).fetchone())
        self.assertEqual(old["status"], "done")
        reviews = [
            dict(r) for r in self.conn.execute(
                """SELECT * FROM tasks
                   WHERE customer_id='CUS-TEST' AND status='open'
                     AND note LIKE '【客户新回复待处理】%'"""
            )
        ]
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0]["event_id"], "EVT-SAFE-REPLY")
        self.assertEqual(reviews[0]["is_send"], 0)
        notices = {
            r["dedupe_key"]: r["is_resolved"]
            for r in self.conn.execute(
                """SELECT dedupe_key,is_resolved FROM crm_notifications
                   WHERE customer_id='CUS-TEST'"""
            )
        }
        self.assertEqual(
            notices["reply-running-followup:TSK-SAFE-REPLY:EVT-SAFE-REPLY"], 1
        )
        self.assertEqual(notices["email-bounce:BOU-KEEP"], 0)
        self.assertEqual(out["items"][0]["safe_write"]["resolved_notifications"], 1)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            email_before,
        )

    def test_safe_write_does_not_close_reply_review_task(self):
        self.add_task(
            "TSK-SAFE-REVIEW",
            "处理客户新回复（Email）：Need quotation",
            kind="action",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,
                 subject,body,created_at
               ) VALUES(
                 'EVT-SAFE-REVIEW','CUS-TEST','Email','in','客户回复',
                 '2026-09-30 11:00:00','Re: inquiry','Need quotation',
                 '2026-09-30 11:00:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO email_inbound(
                 id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,
                 from_addr,subject,body_text,received_at_bj,kind,match_status,
                 customer_id,event_id,task_id,created_at,updated_at
               ) VALUES(
                 'IN-SAFE-REVIEW','INBOX','1','502','<safe-review>','safe-review',
                 'buyer@example.com','Re: inquiry','Need quotation',
                 '2026-09-30 11:00:00','reply','applied','CUS-TEST',
                 'EVT-SAFE-REVIEW','TSK-SAFE-REVIEW',
                 '2026-09-30 11:00:00','2026-09-30 11:00:00'
               )"""
        )
        self.conn.commit()

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 0)
        self.assertEqual(out["selected"], 0)
        self.assertEqual(out["summary"]["skipped_non_safe_due"], 1)
        row = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-SAFE-REVIEW'"
        ).fetchone())
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["processing_state"], "idle")
        self.assertIsNone(row["inferred_task_type"])

    def test_safe_write_defers_provider_draft_action(self):
        self.add_task(
            "TSK-SAFE-DRAFT",
            "若无回复，仅做一次简短转介确认，不重复产品列表",
            kind="follow_up",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 09:05:00',
                                updated_at='2026-09-30 09:05:00'
               WHERE id='TSK-SAFE-DRAFT'"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-SAFE-DRAFT", outbox_id="EML-SAFE-DRAFT",
            sent_at="2026-09-30 09:00:00",
        )
        email_before = self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox"
        ).fetchone()[0]

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 0)
        self.assertEqual(out["selected"], 0)
        self.assertEqual(out["summary"]["safe_write_candidates"], 0)
        self.assertEqual(out["summary"]["skipped_non_safe_due"], 1)
        row = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-SAFE-DRAFT'"
        ).fetchone())
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["processing_state"], "idle")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            email_before,
        )

    def test_safe_write_skips_older_draft_only_task_and_processes_later_safe_task(self):
        self.add_task(
            "TSK-SAFE-OLDER-DRAFT",
            "若无回复，仅做一次简短转介确认",
            kind="follow_up",
            due="2026-09-14 00:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-13 09:05:00',
                                updated_at='2026-09-13 09:05:00'
               WHERE id='TSK-SAFE-OLDER-DRAFT'"""
        )
        self._seed_sent_email(
            "TSK-SAFE-OLDER-DRAFT",
            outbox_id="EML-SAFE-OLDER-DRAFT",
            sent_at="2026-09-13 09:00:00",
        )

        self.add_task(
            "TSK-SAFE-LATER-CLOSE",
            "按顺序发送；邮件未回复后再WhatsApp/备用渠道",
            due="2026-09-15 00:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-12 10:00:00',
                                updated_at='2026-09-12 10:00:00'
               WHERE id='TSK-SAFE-LATER-CLOSE'"""
        )
        self.add_task(
            "TSK-SAFE-LATER-EVIDENCE",
            "内部记录：后续实际触达",
            due="2099-01-01 00:00:00",
        )
        self._seed_sent_email(
            "TSK-SAFE-LATER-EVIDENCE",
            outbox_id="EML-SAFE-LATER-EVIDENCE",
            sent_at="2026-09-23 10:00:00",
        )

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 1)
        self.assertGreaterEqual(out["summary"]["skipped_non_safe_due"], 1)
        self.assertEqual(out["items"][0]["id"], "TSK-SAFE-LATER-CLOSE")
        self.assertEqual(
            out["items"][0]["safe_write"]["action"],
            "closed_superseded_first_touch",
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM tasks WHERE id='TSK-SAFE-OLDER-DRAFT'"
            ).fetchone()["status"],
            "open",
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM tasks WHERE id='TSK-SAFE-LATER-CLOSE'"
            ).fetchone()["status"],
            "done",
        )

    def test_safe_write_blocks_reply_close_when_dispatch_is_still_scheduled(self):
        self.add_task(
            "TSK-SAFE-SCHEDULED",
            "若无回复，仅做一次简短转介确认",
            kind="follow_up",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 09:05:00',
                                updated_at='2026-09-30 09:05:00'
               WHERE id='TSK-SAFE-SCHEDULED'"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-SAFE-SCHEDULED", outbox_id="EML-SAFE-SENT",
            sent_at="2026-09-30 09:00:00",
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,task_id,to_addr,subject,body_text,status,
                 approval_status,content_hash,created_at,updated_at
               ) VALUES(
                 'EML-SAFE-SCHEDULED','CUS-TEST','TSK-SAFE-SCHEDULED',
                 'buyer@example.com','Next','Next body','scheduled','approved',
                 'scheduled-hash','2026-09-30 10:00:00','2026-09-30 10:00:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,
                 subject,body,created_at
               ) VALUES(
                 'EVT-SAFE-SCHEDULED','CUS-TEST','Email','in','客户回复',
                 '2026-09-30 11:00:00','Re: Subject','Got it',
                 '2026-09-30 11:00:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO email_inbound(
                 id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,
                 from_addr,subject,body_text,received_at_bj,kind,match_status,
                 customer_id,event_id,outbox_id,task_id,created_at,updated_at
               ) VALUES(
                 'IN-SAFE-SCHEDULED','INBOX','1','503','<safe-scheduled>','safe-scheduled',
                 'buyer@example.com','Re: Subject','Got it',
                 '2026-09-30 11:00:00','reply','applied','CUS-TEST',
                 'EVT-SAFE-SCHEDULED','EML-SAFE-SENT','TSK-SAFE-SCHEDULED',
                 '2026-09-30 11:00:00','2026-09-30 11:00:00'
               )"""
        )
        self.conn.commit()

        snap = TWS.queue_snapshot(conn=self.conn, limit=100)
        queued = next(x for x in snap["items"] if x["id"] == "TSK-SAFE-SCHEDULED")
        self.assertEqual(queued["queue"], "awaiting_approval")
        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 0)
        self.assertEqual(out["selected"], 0)
        row = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id='TSK-SAFE-SCHEDULED'"
        ).fetchone()
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["processing_state"], "idle")

    def test_safe_write_pauses_customer_and_closes_terminal_no_reply_task(self):
        self.add_task(
            "TSK-SAFE-PAUSE",
            "若无回复则暂停，不再通过info邮箱或WhatsApp重复相同提议",
            kind="follow_up",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 09:05:00',
                                updated_at='2026-09-30 09:05:00'
               WHERE id='TSK-SAFE-PAUSE'"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-SAFE-PAUSE", outbox_id="EML-SAFE-PAUSE",
            sent_at="2026-09-30 09:00:00",
        )

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 1)
        item = out["items"][0]
        self.assertEqual(
            item["safe_write"]["action"], "paused_customer_and_closed_task"
        )
        customer = self.conn.execute(
            "SELECT status FROM customers WHERE id='CUS-TEST'"
        ).fetchone()
        task = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id='TSK-SAFE-PAUSE'"
        ).fetchone()
        self.assertEqual(customer["status"], "暂停")
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["processing_state"], "done")
        changes = [
            dict(r) for r in self.conn.execute(
                """SELECT entity,entity_id,field,old_value,new_value,actor
                   FROM change_log
                   WHERE (entity='customers' AND entity_id='CUS-TEST')
                      OR (entity='tasks' AND entity_id='TSK-SAFE-PAUSE')"""
            )
        ]
        self.assertTrue(any(
            x["entity"] == "customers"
            and x["field"] == "status"
            and x["old_value"] == "已发邮件"
            and x["new_value"] == "暂停"
            and x["actor"] == "task_worker"
            for x in changes
        ))

    def test_safe_write_pause_is_blocked_by_new_timeline_event(self):
        self.add_task(
            "TSK-SAFE-PAUSE-NEW",
            "若无回复则暂停，不再主动联系",
            kind="follow_up",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 09:05:00',
                                updated_at='2026-09-30 09:05:00'
               WHERE id='TSK-SAFE-PAUSE-NEW'"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-SAFE-PAUSE-NEW", outbox_id="EML-SAFE-PAUSE-NEW",
            sent_at="2026-09-30 09:00:00",
        )
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,
                 subject,body,created_at
               ) VALUES(
                 'EVT-SAFE-NEW','CUS-TEST','other','in','内部更新',
                 '2026-09-30 10:00:00','New evidence','new evidence',
                 '2026-09-30 10:00:00'
               )"""
        )
        self.conn.commit()

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 0)
        self.assertEqual(
            out["items"][0]["safe_write"]["reason"],
            "new_customer_evidence_exists",
        )
        customer = self.conn.execute(
            "SELECT status FROM customers WHERE id='CUS-TEST'"
        ).fetchone()
        task = self.conn.execute(
            "SELECT status FROM tasks WHERE id='TSK-SAFE-PAUSE-NEW'"
        ).fetchone()
        self.assertEqual(customer["status"], "已发邮件")
        self.assertEqual(task["status"], "open")

    def test_safe_write_pause_does_not_downgrade_quote_or_sample_customer(self):
        self.add_task(
            "TSK-SAFE-PAUSE-QUOTE",
            "内部复核；无新变化则暂停并安静收尾",
            kind="waiting",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE customers SET status='样品/报价中' WHERE id='CUS-TEST'"""
        )
        self.conn.commit()

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 0)
        self.assertEqual(
            out["items"][0]["safe_write"]["reason"],
            "customer_status_not_pausable:样品/报价中",
        )
        customer = self.conn.execute(
            "SELECT status FROM customers WHERE id='CUS-TEST'"
        ).fetchone()
        task = self.conn.execute(
            "SELECT status FROM tasks WHERE id='TSK-SAFE-PAUSE-QUOTE'"
        ).fetchone()
        self.assertEqual(customer["status"], "样品/报价中")
        self.assertEqual(task["status"], "open")

    def test_safe_write_moves_terminal_task_to_default_30_day_low_frequency(self):
        self.add_task(
            "TSK-SAFE-LOW",
            "若无人工回复，转低频观察；不再重复发送产品列表",
            kind="follow_up",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 09:05:00',
                                updated_at='2026-09-30 09:05:00'
               WHERE id='TSK-SAFE-LOW'"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-SAFE-LOW", outbox_id="EML-SAFE-LOW",
            sent_at="2026-09-30 09:00:00",
        )

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 1)
        result = out["items"][0]["safe_write"]
        self.assertEqual(result["action"], "moved_to_low_frequency")
        self.assertEqual(result["interval_days"], 30)
        self.assertTrue(result["customer_status_unchanged"])
        old = self.conn.execute(
            "SELECT status FROM tasks WHERE id='TSK-SAFE-LOW'"
        ).fetchone()
        self.assertEqual(old["status"], "done")
        customer = self.conn.execute(
            "SELECT status FROM customers WHERE id='CUS-TEST'"
        ).fetchone()
        self.assertEqual(customer["status"], "已发邮件")
        future = dict(self.conn.execute(
            """SELECT * FROM tasks
               WHERE customer_id='CUS-TEST' AND status='open'
                 AND kind='waiting' AND note LIKE '%来源待办：TSK-SAFE-LOW%'"""
        ).fetchone())
        self.assertTrue(future["action"].startswith("低频复核"))
        self.assertEqual(future["is_send"], 0)
        self.assertEqual(future["priority"], "C")
        self.assertIn("复核周期：30 天", future["note"])
        self.assertTrue(future["due_date"].startswith("2026-10-30"))
        self.assertEqual(future["task_type"], "low_frequency_review")
        self.assertEqual(future["rule_version"], "task-rule-v1")
        self.assertEqual(future["trigger_type"], "due_at")
        self.assertEqual(future["source_task_id"], "TSK-SAFE-LOW")
        self.assertEqual(future["auto_policy"], "low_frequency")
        self.assertEqual(future["requires_approval"], 0)

        second = TWS.process_batch(10, mode="safe_write")
        count = self.conn.execute(
            """SELECT COUNT(*) FROM tasks
               WHERE customer_id='CUS-TEST'
                 AND note LIKE '%来源待办：TSK-SAFE-LOW%'"""
        ).fetchone()[0]
        self.assertEqual(count, 1)
        self.assertEqual(second["summary"]["would_create_draft"], 0)

    def test_low_frequency_explicit_90_days_is_preserved(self):
        self.add_task(
            "TSK-SAFE-LOW90",
            "若无回复则转低频维护，90天后仅做一次内部需求复核",
            kind="follow_up",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 09:05:00',
                                updated_at='2026-09-30 09:05:00'
               WHERE id='TSK-SAFE-LOW90'"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-SAFE-LOW90", outbox_id="EML-SAFE-LOW90",
            sent_at="2026-09-30 09:00:00",
        )

        out = TWS.process_batch(1, mode="safe_write")
        result = out["items"][0]["safe_write"]
        self.assertEqual(result["action"], "moved_to_low_frequency")
        self.assertEqual(result["interval_days"], 90)
        future = self.conn.execute(
            """SELECT due_date,note FROM tasks
               WHERE customer_id='CUS-TEST' AND status='open'
                 AND note LIKE '%来源待办：TSK-SAFE-LOW90%'"""
        ).fetchone()
        self.assertTrue(future["due_date"].startswith("2026-12-29"))
        self.assertIn("复核周期：90 天", future["note"])

    def test_explicit_pause_takes_precedence_over_low_frequency(self):
        self.add_task(
            "TSK-SAFE-LOW-PAUSE",
            "若无回复则转低频维护并暂停，不再主动触达",
            kind="follow_up",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 09:05:00',
                                updated_at='2026-09-30 09:05:00'
               WHERE id='TSK-SAFE-LOW-PAUSE'"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-SAFE-LOW-PAUSE", outbox_id="EML-SAFE-LOW-PAUSE",
            sent_at="2026-09-30 09:00:00",
        )

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(
            out["items"][0]["safe_write"]["action"],
            "paused_customer_and_closed_task",
        )
        customer = self.conn.execute(
            "SELECT status FROM customers WHERE id='CUS-TEST'"
        ).fetchone()
        self.assertEqual(customer["status"], "暂停")
        count = self.conn.execute(
            """SELECT COUNT(*) FROM tasks
               WHERE customer_id='CUS-TEST'
                 AND note LIKE '%来源待办：TSK-SAFE-LOW-PAUSE%'"""
        ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_low_frequency_transition_is_blocked_by_new_evidence(self):
        self.add_task(
            "TSK-SAFE-LOW-NEW",
            "若无回复则转低频观察",
            kind="follow_up",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 09:05:00',
                                updated_at='2026-09-30 09:05:00'
               WHERE id='TSK-SAFE-LOW-NEW'"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-SAFE-LOW-NEW", outbox_id="EML-SAFE-LOW-NEW",
            sent_at="2026-09-30 09:00:00",
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,is_primary,verified_at
               ) VALUES(
                 'CON-LOW-NEW','CUS-TEST','New Buyer','newbuyer@example.com',0,
                 '2026-09-30 10:00:00'
               )"""
        )
        self.conn.commit()

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 0)
        self.assertEqual(
            out["items"][0]["safe_write"]["reason"],
            "new_customer_evidence_exists",
        )
        row = self.conn.execute(
            "SELECT status FROM tasks WHERE id='TSK-SAFE-LOW-NEW'"
        ).fetchone()
        self.assertEqual(row["status"], "open")

    def test_due_low_frequency_review_rolls_forward_without_changing_customer_status(self):
        self.add_task(
            "TSK-SAFE-LOW-ROLL",
            "低频复核客户是否有新项目；无新增价值则继续安静等待",
            kind="waiting",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET priority='C',
                                created_at='2026-09-01 12:00:00',
                                updated_at='2026-09-01 12:00:00'
               WHERE id='TSK-SAFE-LOW-ROLL'"""
        )
        self.conn.commit()

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 1)
        result = out["items"][0]["safe_write"]
        self.assertEqual(result["action"], "moved_to_low_frequency")
        self.assertEqual(result["interval_days"], 30)
        old = self.conn.execute(
            "SELECT status FROM tasks WHERE id='TSK-SAFE-LOW-ROLL'"
        ).fetchone()
        self.assertEqual(old["status"], "done")
        customer = self.conn.execute(
            "SELECT status FROM customers WHERE id='CUS-TEST'"
        ).fetchone()
        self.assertEqual(customer["status"], "已发邮件")
        future = self.conn.execute(
            """SELECT * FROM tasks
               WHERE customer_id='CUS-TEST' AND status='open'
                 AND note LIKE '%来源待办：TSK-SAFE-LOW-ROLL%'"""
        ).fetchone()
        self.assertIsNotNone(future)
        self.assertEqual(future["kind"], "waiting")
        self.assertEqual(future["is_send"], 0)
        self.assertTrue(future["action"].startswith("低频复核"))
        self.assertTrue(future["due_date"].startswith("2026-10-30"))


    def test_legacy_quote_sample_status_without_active_opportunity_can_roll_low_frequency(self):
        self.conn.execute("UPDATE customers SET status='样品/报价中' WHERE id='CUS-TEST'")
        self.add_task(
            "TSK-SAFE-LOW-LEGACY-QUOTE",
            "低频复核客户是否有新项目；无新增价值则继续安静等待",
            kind="waiting",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET priority='C', created_at='2026-09-01 12:00:00',
                                updated_at='2026-09-01 12:00:00'
               WHERE id='TSK-SAFE-LOW-LEGACY-QUOTE'"""
        )
        self.conn.commit()
        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 1)
        self.assertEqual(out["items"][0]["safe_write"]["action"], "moved_to_low_frequency")
        self.assertEqual(
            self.conn.execute("SELECT status FROM tasks WHERE id='TSK-SAFE-LOW-LEGACY-QUOTE'").fetchone()[0],
            "done",
        )
        self.assertEqual(
            self.conn.execute("SELECT status FROM customers WHERE id='CUS-TEST'").fetchone()[0],
            "样品/报价中",
        )

    def test_safe_write_contact_research_closes_task_when_candidate_found(self):
        self.add_task(
            "TSK-SAFE-RESEARCH",
            "继续寻找采购/R&D联系人",
            kind="action",
            due="2026-09-30 12:00:00",
        )
        original = TWS.CRS.research_customer_contacts
        email_before = self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox"
        ).fetchone()[0]
        wa_before = self.conn.execute(
            "SELECT COUNT(*) FROM whatsapp_outbox"
        ).fetchone()[0]

        def fake_research(conn, customer_id):
            conn.execute(
                """INSERT INTO contacts(
                     id,customer_id,name,role,role_class,email,is_primary,is_fallback,
                     is_do_not_send,source,verify_result,verify_note
                   ) VALUES(
                     'CON-RESEARCH',?,'Buyer','Procurement Manager','采购',
                     'buyer@example.com',0,0,1,'Agent官网研究:https://example.com/contact',
                     '待核验','Agent官网研究候选；自动核验通过前禁止外发'
                   )""",
                (customer_id,),
            )
            return {
                "ok": True,
                "status": "contact_found",
                "created_count": 1,
                "existing_count": 0,
                "conflict_count": 0,
                "created": [{"id": "CON-RESEARCH"}],
            }

        TWS.CRS.research_customer_contacts = fake_research
        try:
            out = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.CRS.research_customer_contacts = original

        self.assertEqual(out["summary"]["safe_writes_executed"], 1)
        result = out["items"][0]["safe_write"]
        self.assertEqual(result["action"], "researched_contacts_found")
        self.assertEqual(result["created_contact_ids"], ["CON-RESEARCH"])
        task = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id='TSK-SAFE-RESEARCH'"
        ).fetchone()
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["processing_state"], "done")
        contact = self.conn.execute(
            "SELECT * FROM contacts WHERE id='CON-RESEARCH'"
        ).fetchone()
        self.assertEqual(contact["verify_result"], "待核验")
        self.assertEqual(contact["is_do_not_send"], 1)
        self.assertEqual(contact["is_primary"], 0)
        self.assertEqual(contact["is_fallback"], 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            email_before,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],
            wa_before,
        )

    def test_safe_write_contact_research_reschedules_when_nothing_new_found(self):
        self.add_task(
            "TSK-SAFE-RESEARCH-NONE",
            "继续寻找采购/R&D联系人",
            kind="action",
            due="2026-09-30 12:00:00",
        )
        original = TWS.CRS.research_customer_contacts
        TWS.CRS.research_customer_contacts = lambda conn, customer_id: {
            "ok": True,
            "status": "no_contact_found",
            "created_count": 0,
            "existing_count": 0,
            "conflict_count": 0,
            "created": [],
        }
        try:
            out = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.CRS.research_customer_contacts = original

        self.assertEqual(out["summary"]["safe_writes_executed"], 1)
        result = out["items"][0]["safe_write"]
        self.assertEqual(result["action"], "rescheduled_contact_research")
        self.assertEqual(result["retry_days"], 1)
        self.assertEqual(result["research_attempt"], 1)
        task = self.conn.execute(
            """SELECT status,processing_state,claimed_by,due_date,note
               FROM tasks WHERE id='TSK-SAFE-RESEARCH-NONE'"""
        ).fetchone()
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["processing_state"], "idle")
        self.assertIsNone(task["claimed_by"])
        self.assertTrue(task["due_date"].startswith("2026-10-01"))
        self.assertIn("第1轮", task["note"])
        self.assertIn("1天后自动重试", task["note"])
        changes = [
            dict(r) for r in self.conn.execute(
                """SELECT * FROM change_log
                   WHERE entity='tasks' AND entity_id='TSK-SAFE-RESEARCH-NONE'
                     AND field='due_date'"""
            )
        ]
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["actor"], "task_worker")

    def test_contact_research_retry_schedule_escalates_1_3_7_30_days(self):
        task = {"note": ""}
        self.assertEqual(TWS._contact_research_retry_days(task), 1)
        task["note"] = "【Agent联系人研究】2026-10-01 10:00:00：第1轮；uncertain；1天后自动重试。"
        self.assertEqual(TWS._contact_research_retry_days(task), 3)
        task["note"] += "\n【Agent联系人研究】2026-10-04 10:00:00：第2轮；uncertain；3天后自动重试。"
        self.assertEqual(TWS._contact_research_retry_days(task), 7)
        task["note"] += "\n【Agent联系人研究】2026-10-11 10:00:00：第3轮；uncertain；7天后自动重试。"
        self.assertEqual(TWS._contact_research_retry_days(task), 30)

    def test_high_confidence_provider_nonbuyer_moves_contact_research_to_low_frequency(self):
        review = {
            "decision": "nonbuyer", "confidence": 0.91,
            "evidence_refs": [{"source_url": "https://example.com", "excerpt": "directory"}],
        }
        self.assertEqual(TWS._contact_research_retry_days({"note": ""}, provider_review=review), 30)

    def test_legacy_contact_research_line_does_not_advance_new_retry_ladder(self):
        task = {"note": "【Agent联系人研究】2026-10-02 15:01:28：needs_manual_review；30天后自动重试。"}
        self.assertEqual(TWS._contact_research_attempt_no(task), 1)
        self.assertEqual(TWS._contact_research_retry_days(task), 1)

    def test_provider_is_required_before_reschedule_when_official_evidence_exists(self):
        self.add_task(
            "TSK-SAFE-RESEARCH-PROVIDER",
            "继续寻找采购/R&D联系人",
            kind="action",
            due="2026-09-30 12:00:00",
        )
        original_research = TWS.CRS.research_customer_contacts
        original_provider = TWS.CRS.provider_review_customer_relevance
        calls = []
        def assert_writer_available(conn):
            self.assertFalse(conn.in_transaction)
            import sqlite3
            with sqlite3.connect(self.path, timeout=0.1) as other:
                other.execute("BEGIN IMMEDIATE")
                other.rollback()
        def research(conn, customer_id):
            assert_writer_available(conn)
            # Model the researcher's candidate/evidence checkpoint.
            conn.execute("UPDATE customers SET updated_at=updated_at WHERE id=?", (customer_id,))
            return {
                "ok": True,
                "status": "needs_manual_review",
                "official_evidence": [{"source_url": "https://example.com/about", "excerpt": "official company profile"}],
                "created_count": 0,
                "actionable_created_count": 0,
                "existing_count": 0,
                "actionable_existing_count": 0,
                "conflict_count": 0,
                "created": [],
            }
        TWS.CRS.research_customer_contacts = research
        def provider(conn, customer_id, result):
            assert_writer_available(conn)
            calls.append((customer_id, result["official_evidence"][0]["source_url"]))
            return {
                "decision": "uncertain", "confidence": 0.74,
                "business_role": "manufacturer", "reason": "官网显示制造业务，但采购职责未确认。",
                "evidence_refs": [{"source_url": "https://example.com/about", "excerpt": "official company profile"}],
            }
        TWS.CRS.provider_review_customer_relevance = provider
        try:
            out = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.CRS.research_customer_contacts = original_research
            TWS.CRS.provider_review_customer_relevance = original_provider
        result = out["items"][0]["safe_write"]
        self.assertEqual(calls, [("CUS-TEST", "https://example.com/about")])
        self.assertTrue(result["provider_review_required"])
        self.assertFalse(result["provider_retry_pending"])
        self.assertEqual(result["retry_days"], 1)
        task = self.conn.execute("SELECT note FROM tasks WHERE id='TSK-SAFE-RESEARCH-PROVIDER'").fetchone()
        self.assertIn("Provider复核=uncertain(0.74)", task["note"])

    def test_provider_failure_retries_in_one_day_without_advancing_ladder(self):
        self.add_task(
            "TSK-SAFE-RESEARCH-PROVIDER-FAIL",
            "继续寻找采购/R&D联系人",
            kind="action",
            due="2026-09-30 12:00:00",
        )
        original_research = TWS.CRS.research_customer_contacts
        original_provider = TWS.CRS.provider_review_customer_relevance
        TWS.CRS.research_customer_contacts = lambda conn, customer_id: {
            "ok": True,
            "status": "needs_manual_review",
            "official_evidence": [{"source_url": "https://example.com/about", "excerpt": "official company profile"}],
            "created_count": 0,
            "actionable_created_count": 0,
            "existing_count": 0,
            "actionable_existing_count": 0,
            "conflict_count": 0,
            "created": [],
        }
        TWS.CRS.provider_review_customer_relevance = lambda conn, customer_id, result: {
            "decision": "uncertain", "confidence": 0.0, "business_role": "unknown",
            "reason": "AI Provider 当前不可用。", "evidence_refs": [],
            "provider_error": "provider_unavailable",
        }
        try:
            out = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.CRS.research_customer_contacts = original_research
            TWS.CRS.provider_review_customer_relevance = original_provider
        result = out["items"][0]["safe_write"]
        self.assertTrue(result["provider_review_required"])
        self.assertTrue(result["provider_retry_pending"])
        self.assertEqual(result["retry_days"], 1)
        task = self.conn.execute("SELECT note FROM tasks WHERE id='TSK-SAFE-RESEARCH-PROVIDER-FAIL'").fetchone()
        self.assertIn("Provider复核暂不可用/失败", task["note"])
        self.assertIn("本次不计入1/3/7/30渐进轮次", task["note"])
        self.assertEqual(TWS._contact_research_attempt_no({"note": task["note"]}), 1)

    def test_draft_mode_creates_only_awaiting_approval_followup_and_keeps_task_open(self):
        self.add_task(
            "TSK-DRAFT-FUP",
            "若无回复，准备一次简短邮件跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,is_primary,is_do_not_send
               ) VALUES(
                 'CON-DRAFT','CUS-TEST','Buyer','buyer@example.com',1,0
               )"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-DRAFT-FUP", outbox_id="EML-DRAFT-ANCHOR",
            sent_at="2026-09-30 09:00:00",
        )

        original = TWS._generate_followup_draft

        def fake_generate(conn, task_id):
            now = db.now_str()
            conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,contact_id,task_id,to_addr,subject,body_text,
                     status,approval_status,content_hash,created_at,updated_at
                   ) VALUES(
                     'EML-DRAFT-MODE','CUS-TEST','CON-DRAFT',?,
                     'buyer@example.com','Follow-up','Body',
                     'awaiting_approval','awaiting_approval','draft-mode-hash',?,?
                   )""",
                (task_id, now, now),
            )
            return {
                "status": "generated",
                "outbox_id": "EML-DRAFT-MODE",
                "created_draft": True,
            }

        TWS._generate_followup_draft = fake_generate
        try:
            out = TWS.process_batch(1, mode="draft")
        finally:
            TWS._generate_followup_draft = original

        self.assertEqual(out["summary"]["drafts_prepared"], 1)
        self.assertEqual(out["summary"]["would_approve"], 0)
        self.assertEqual(out["summary"]["would_schedule"], 0)
        self.assertEqual(out["summary"]["would_send"], 0)
        result = out["items"][0]["draft_mode"]
        self.assertTrue(result["executed"])
        self.assertEqual(result["action"], "created_awaiting_approval_draft")
        self.assertFalse(result["approved"])
        self.assertFalse(result["scheduled"])
        self.assertFalse(result["sent"])
        task = self.conn.execute(
            """SELECT status,processing_state,claimed_by,lease_until
               FROM tasks WHERE id='TSK-DRAFT-FUP'"""
        ).fetchone()
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["processing_state"], "awaiting_approval")
        self.assertIsNone(task["claimed_by"])
        self.assertIsNone(task["lease_until"])
        draft = self.conn.execute(
            """SELECT status,approval_status,scheduled_at,sent_at
               FROM email_outbox WHERE id='EML-DRAFT-MODE'"""
        ).fetchone()
        self.assertEqual(draft["status"], "awaiting_approval")
        self.assertEqual(draft["approval_status"], "awaiting_approval")
        self.assertIsNone(draft["scheduled_at"])
        self.assertIsNone(draft["sent_at"])

        second = TWS.process_batch(10, mode="draft")
        self.assertEqual(second["summary"]["drafts_prepared"], 0)
        count = self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox WHERE task_id='TSK-DRAFT-FUP' AND status='awaiting_approval'"
        ).fetchone()[0]
        self.assertEqual(count, 1)
        task_after_second = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id='TSK-DRAFT-FUP'"
        ).fetchone()
        self.assertEqual(task_after_second["status"], "open")
        self.assertEqual(task_after_second["processing_state"], "awaiting_approval")

    def test_structured_email_channel_bypasses_legacy_prose_ambiguity(self):
        import email_followup_service as EFS
        self.add_task(
            "TSK-STRUCT-EMAIL",
            "第3-5天跟进：确认采购/技术评估范围；不重复完整产品列表",
            note="【系统节奏任务 customer-cadence-v2】第3-5天 节点。",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.set_structured(
            "TSK-STRUCT-EMAIL", "no_reply_followup",
            {
                "on_reply": "analyze_reply",
                "on_no_reply": "prepare_followup",
                "on_bounce": "disable_bounced_contact",
                "after_max_attempts": "low_frequency",
                "channel": "email",
                "allow_channel_switch": False,
                "requires_approval": True,
            },
            auto_policy="prepare_followup", max_attempts=4,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,is_primary,is_do_not_send
               ) VALUES(
                 'CON-STRUCT-EMAIL','CUS-TEST','Buyer','buyer@example.com',1,0
               )"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-STRUCT-EMAIL",
            outbox_id="EML-STRUCT-EMAIL-ANCHOR",
            sent_at="2026-09-30 09:00:00",
        )
        task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-STRUCT-EMAIL'"
        ).fetchone())
        customer = dict(self.conn.execute(
            "SELECT * FROM customers WHERE id='CUS-TEST'"
        ).fetchone())
        blocker, anchor_at, contact = EFS._block_reason(
            self.conn, task, customer, now=self.now
        )
        self.assertIsNone(blocker)
        self.assertTrue(anchor_at)
        self.assertEqual(contact["id"], "CON-STRUCT-EMAIL")

    def test_admin_other_event_text_does_not_count_as_sent_evidence(self):
        event = {
            "direction": "out",
            "channel": "other",
            "event_type": "准备",
            "subject": "取消重复开发",
            "summary": "历史开发记录确认9月8日已发送首轮；从重复批次移除",
            "body": "历史记录说明，不是邮件系统发送回写",
            "outcome": None,
            "message_id": None,
            "source": "历史导入",
        }
        self.assertFalse(TWS._reliable_sent_event(event))

    def test_manual_email_event_with_explicit_sent_text_can_count_as_sent_evidence(self):
        event = {
            "direction": "out",
            "channel": "email",
            "event_type": "跟进",
            "summary": "邮件已发送",
            "body": "用户确认本邮件已发送",
            "outcome": "已发送",
            "message_id": None,
            "source": "人工确认",
        }
        self.assertTrue(TWS._reliable_sent_event(event))

    def test_draft_mode_promotes_due_waiting_no_reply_to_approval_gated_email_followup(self):
        self.add_task(
            "TSK-DRAFT-WAIT-ACTIVATE",
            "若无回复则一次简短跟进",
            kind="waiting",
            due="2026-09-30 12:00:00",
            is_send=0,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,is_primary,is_do_not_send
               ) VALUES(
                 'CON-DRAFT-WAIT','CUS-TEST','Buyer','wait@example.com',1,0
               )"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-DRAFT-WAIT-ACTIVATE",
            outbox_id="EML-DRAFT-WAIT-ANCHOR",
            sent_at="2026-09-30 09:00:00",
        )
        original = TWS._generate_followup_draft

        def fake_generate(conn, task_id):
            task = dict(conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())
            self.assertEqual(task["kind"], "follow_up")
            self.assertEqual(task["is_send"], 1)
            self.assertEqual(task["task_type"], "no_reply_followup")
            self.assertEqual(task["auto_policy"], "prepare_followup")
            self.assertEqual(json.loads(task["policy_json"])["channel"], "email")
            self.assertEqual(task["requires_approval"], 1)
            now = db.now_str()
            conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,contact_id,task_id,to_addr,subject,body_text,
                     status,approval_status,content_hash,created_at,updated_at
                   ) VALUES(
                     'EML-DRAFT-WAIT','CUS-TEST','CON-DRAFT-WAIT',?,
                     'wait@example.com','Follow-up','Body',
                     'awaiting_approval','awaiting_approval','wait-hash',?,?
                   )""",
                (task_id, now, now),
            )
            return {"status": "generated", "outbox_id": "EML-DRAFT-WAIT", "created_draft": True}

        TWS._generate_followup_draft = fake_generate
        try:
            out = TWS.process_batch(1, mode="draft", draft_scope="existing_customer")
        finally:
            TWS._generate_followup_draft = original
        self.assertEqual(out["summary"]["drafts_prepared"], 1)
        result = out["items"][0]["draft_mode"]
        self.assertEqual(result["action"], "created_awaiting_approval_draft")
        self.assertFalse(result["approved"])
        self.assertFalse(result["scheduled"])
        self.assertFalse(result["sent"])
        task = self.conn.execute(
            "SELECT kind,is_send,task_type,processing_state FROM tasks WHERE id='TSK-DRAFT-WAIT-ACTIVATE'"
        ).fetchone()
        self.assertEqual(task["kind"], "follow_up")
        self.assertEqual(task["is_send"], 1)
        self.assertEqual(task["task_type"], "no_reply_followup")
        self.assertEqual(task["processing_state"], "awaiting_approval")

    def test_legacy_waiting_value_added_followup_wording_is_actionable(self):
        self.add_task(
            "TSK-VALUE-FUP",
            "复核首封邮件回复；如仍无回复，评估是否用HALS/AO简短对照资料形成有新增价值的首次跟进，不重复询问采购范围",
            kind="waiting",
            due="2026-09-30 12:00:00",
            is_send=0,
        )
        self._seed_sent_email(
            "TSK-VALUE-FUP", outbox_id="EML-VALUE-FUP-ANCHOR", sent_at="2026-09-24 09:00:00"
        )
        context = TWS.load_task_context(self.conn, "TSK-VALUE-FUP")
        classification = TWS.classify_task(context["task"])
        facts = TWS.evaluate_task_facts(context, classification)
        plan = TWS.plan_task_action(context, classification, facts)
        self.assertEqual(classification["inferred_task_type"], "waiting_reply")
        self.assertTrue(facts["may_prepare_draft"])
        self.assertEqual(plan["action"], "would_prepare_followup_draft")
        self.assertTrue(plan["requires_provider"])

    def test_draft_mode_skips_non_draft_due_task_and_reaches_followup(self):
        self.add_task(
            "TSK-DRAFT-BLOCKER",
            "仅等待回复，不创建新草稿",
            kind="waiting",
            due="2026-09-01 09:00:00",
            is_send=0,
        )
        self.add_task(
            "TSK-DRAFT-REACH",
            "若无回复，准备一次简短邮件跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,is_primary,is_do_not_send
               ) VALUES(
                 'CON-DRAFT-REACH','CUS-TEST','Buyer','reach@example.com',1,0
               )"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-DRAFT-REACH", outbox_id="EML-DRAFT-REACH-ANCHOR",
            sent_at="2026-09-30 09:00:00",
        )
        original = TWS._generate_followup_draft
        def fake_generate(conn, task_id):
            now = db.now_str()
            conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,contact_id,task_id,to_addr,subject,body_text,
                     status,approval_status,content_hash,created_at,updated_at
                   ) VALUES(
                     'EML-DRAFT-REACH','CUS-TEST','CON-DRAFT-REACH',?,
                     'reach@example.com','Follow-up','Body',
                     'awaiting_approval','awaiting_approval','reach-hash',?,?
                   )""",
                (task_id, now, now),
            )
            return {
                "status": "generated",
                "outbox_id": "EML-DRAFT-REACH",
                "created_draft": True,
            }
        TWS._generate_followup_draft = fake_generate
        try:
            out = TWS.process_batch(1, mode="draft", draft_scope="existing_customer")
        finally:
            TWS._generate_followup_draft = original
        self.assertEqual(out["summary"]["drafts_prepared"], 1)
        self.assertEqual(out["items"][0]["id"], "TSK-DRAFT-REACH")
        self.assertGreaterEqual(out["summary"]["draft_candidates"], 1)

    def test_draft_mode_closes_cadence_snapshot_superseded_by_new_real_send(self):
        self.add_task(
            "TSK-CAD-SUPERSEDED",
            "第7-10天跟进：只围绕最相关产品提供新增价值",
            note=(
                "【系统节奏任务 customer-cadence-v2】第7-10天 节点。\n"
                "首次触达：2026-09-24 17:30:01；最近外发：2026-09-24 17:30:01；已记录外发 1 次。"
            ),
            kind="follow_up",
            due="2026-10-01 15:00:00",
            is_send=1,
        )
        self.set_structured(
            "TSK-CAD-SUPERSEDED", "no_reply_followup",
            {
                "on_reply": "analyze_reply",
                "on_no_reply": "prepare_followup",
                "on_bounce": "disable_bounced_contact",
                "after_max_attempts": "low_frequency",
                "channel": "email",
                "allow_channel_switch": False,
                "requires_approval": True,
            },
            auto_policy="prepare_followup", max_attempts=4,
        )
        self._seed_sent_email(
            "TSK-CAD-SUPERSEDED",
            outbox_id="EML-CAD-SUPERSEDED-FIRST",
            sent_at="2026-09-24 17:30:01",
        )
        self._seed_sent_email(
            "TSK-CAD-SUPERSEDED",
            outbox_id="EML-CAD-SUPERSEDED-NEW",
            sent_at="2026-10-02 19:50:01",
        )
        original = TWS._generate_followup_draft
        TWS._generate_followup_draft = lambda conn, task_id: (_ for _ in ()).throw(
            AssertionError("Provider must not run for a cadence task superseded by a newer send")
        )
        try:
            out = TWS._draft_items(
                [{"id": "TSK-CAD-SUPERSEDED"}], run_id="draft-superseded-test"
            )
        finally:
            TWS._generate_followup_draft = original
        result = out[0]["draft_mode"]
        self.assertEqual(result["action"], "cadence_superseded_by_new_outbound")
        self.assertTrue(result["internal_fix_executed"])
        self.assertFalse(result["sent"])
        source = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id='TSK-CAD-SUPERSEDED'"
        ).fetchone()
        self.assertEqual(source["status"], "done")
        self.assertEqual(source["processing_state"], "done")
        successor = self.conn.execute(
            """SELECT action,due_date,status,source_task_id FROM tasks
               WHERE source_task_id='TSK-CAD-SUPERSEDED' ORDER BY id DESC LIMIT 1"""
        ).fetchone()
        self.assertIsNotNone(successor)
        self.assertEqual(successor["status"], "open")
        self.assertIn("第15天", successor["action"])
        self.assertGreater(successor["due_date"], "2026-10-02 19:50")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id='TSK-CAD-SUPERSEDED' AND status='awaiting_approval'"
            ).fetchone()[0],
            0,
        )

    def test_cadence_provider_failure_schedules_automatic_retry_not_human(self):
        self.add_task(
            "TSK-CAD-PROVIDER-RETRY",
            "第3-5天跟进：确认是否属于其采购/技术评估范围；不重复完整产品列表",
            note="【系统节奏任务 customer-cadence-v2】第3-5天 节点。",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.set_structured(
            "TSK-CAD-PROVIDER-RETRY", "no_reply_followup",
            {
                "on_reply": "analyze_reply",
                "on_no_reply": "prepare_followup",
                "on_bounce": "disable_bounced_contact",
                "after_max_attempts": "low_frequency",
                "channel": "email",
                "allow_channel_switch": False,
                "requires_approval": True,
            },
            auto_policy="prepare_followup", max_attempts=4,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,is_primary,is_do_not_send
               ) VALUES(
                 'CON-CAD-PROVIDER','CUS-TEST','Buyer','buyer@example.com',1,0
               )"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-CAD-PROVIDER-RETRY",
            outbox_id="EML-CAD-PROVIDER-ANCHOR",
            sent_at="2026-09-30 09:00:00",
        )
        original = TWS._generate_followup_draft
        TWS._generate_followup_draft = lambda conn, task_id: {
            "status": "failed",
            "failure_kind": "provider_error",
            "block_reason": "Selected model is at capacity",
            "outbox_id": None,
            "created_draft": False,
            "channel": "email",
            "provider_failure_persisted": True,
        }
        try:
            out = TWS.process_batch(
                1, mode="draft", draft_scope="existing_customer"
            )
        finally:
            TWS._generate_followup_draft = original
        result = out["items"][0]["draft_mode"]
        self.assertEqual(result["action"], "provider_retry_scheduled")
        self.assertEqual(result["retry_attempt"], 1)
        task = self.conn.execute(
            """SELECT processing_state,next_worker_at,note
               FROM tasks WHERE id='TSK-CAD-PROVIDER-RETRY'"""
        ).fetchone()
        self.assertEqual(task["processing_state"], "idle")
        self.assertTrue(task["next_worker_at"])
        self.assertIn("【跟进Provider自动重试】第1次", task["note"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id='TSK-CAD-PROVIDER-RETRY' AND status='awaiting_approval'"
            ).fetchone()[0],
            0,
        )

    def test_referral_followup_is_fulfilled_when_same_referred_contact_was_already_reached_on_other_task(self):
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,phone,whatsapp,is_primary,is_do_not_send
               ) VALUES(
                 'CON-REF-SENT','CUS-TEST','Naser Ahmed','+8801913399399',
                 '+8801913399399',1,0
               )"""
        )
        self.add_task(
            "TSK-REF-SOURCE-SENT", "已审批 WhatsApp 首触达",
            kind="action", due="2026-09-30 12:00:00", is_send=1,
        )
        self.conn.execute(
            """INSERT INTO whatsapp_outbox(
                 id,customer_id,contact_id,task_id,recipient_name,phone_e164,message,
                 send_at_beijing,mode,status,approval_status,content_hash,executed_at,
                 created_at,updated_at
               ) VALUES(
                 'WAO-REF-SENT','CUS-TEST','CON-REF-SENT','TSK-REF-SOURCE-SENT',
                 'Naser Ahmed','8801913399399','Hello','2026-09-30 12:30','auto_send',
                 'sent','approved','wa-ref-sent','2026-09-30 12:31:00',
                 '2026-09-30 12:00:00','2026-09-30 12:31:00'
               )"""
        )
        self.conn.execute(
            "UPDATE tasks SET status='done',processing_state='done',done_at='2026-09-30 12:31:00' WHERE id='TSK-REF-SOURCE-SENT'"
        )
        self.add_task(
            "TSK-REF-DUP-AFTER-SENT", "联系客户转介绍联系人 Naser Ahmed",
            note=(
                "【客户转介绍自动识别】\n"
                "新联系人：Naser Ahmed\n"
                "referral_contact_id=CON-REF-SENT"
            ),
            kind="action", due="2026-10-03 16:45:03", is_send=1,
        )
        self.set_structured(
            "TSK-REF-DUP-AFTER-SENT", "referral_followup",
            {
                "on_reply":"analyze_reply", "on_no_reply":"prepare_followup",
                "on_bounce":"disable_bounced_contact", "on_no_contact":"research_contact",
                "after_max_attempts":"low_frequency", "channel":"whatsapp",
                "allow_channel_switch":False, "requires_approval":True,
            },
            auto_policy="prepare_referral", max_attempts=2,
        )
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,body,source,created_at
               ) VALUES(
                 'EVT-REF-SENT-DUP','CUS-TEST','CON-REF-SENT','whatsapp','in','客户回复',
                 '2026-10-03 16:40:00','Please contact Naser Ahmed','test','2026-10-03 16:40:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO referral_detection(
                 id,customer_id,source_channel,source_event_id,fingerprint,referred_name,
                 referred_phone,confidence,domain_match,explicit_referral,status,contact_id,
                 task_id,evidence_json,created_at,updated_at
               ) VALUES(
                 'REF-SENT-DUP','CUS-TEST','whatsapp','EVT-REF-SENT-DUP','fp-ref-sent',
                 'Naser Ahmed','8801913399399',0.99,1,1,'auto_applied_no_draft',
                 'CON-REF-SENT','TSK-REF-DUP-AFTER-SENT','{}',
                 '2026-10-03 16:45:03','2026-10-03 16:45:03'
               )"""
        )
        self.conn.commit()
        match = TWS._fulfilled_task_match(
            self.conn,
            dict(self.conn.execute("SELECT * FROM tasks WHERE id='TSK-REF-DUP-AFTER-SENT'").fetchone()),
        )
        self.assertEqual(match["reason"], "referral_contact_already_reached")
        self.assertEqual(match["evidence"]["contact_id"], "CON-REF-SENT")
        self.assertEqual(match["evidence"]["outbox_id"], "WAO-REF-SENT")
        self.assertEqual(match["evidence"]["source_task_id"], "TSK-REF-SOURCE-SENT")
        out = TWS.close_fulfilled_tasks(self.conn, run_id="safe-referral-contact-sent")
        self.conn.commit()
        self.assertEqual(out["closed_count"], 1)
        row = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id='TSK-REF-DUP-AFTER-SENT'"
        ).fetchone()
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["processing_state"], "done")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox WHERE task_id='TSK-REF-DUP-AFTER-SENT'").fetchone()[0],
            0,
        )

    def test_referral_provider_failure_schedules_automatic_retry_not_template_or_human(self):
        self.add_task(
            "TSK-REF-PROVIDER-RETRY",
            "联系客户转介绍联系人 New Buyer",
            note=(
                "【客户转介绍自动识别】\n"
                "新联系人：New Buyer buyer@example.com\n"
                "referral_contact_id=CON-REF-RETRY"
            ),
            kind="action",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.set_structured(
            "TSK-REF-PROVIDER-RETRY", "referral_followup",
            {
                "on_reply": "analyze_reply",
                "on_no_reply": "prepare_followup",
                "on_bounce": "disable_bounced_contact",
                "on_no_contact": "research_contact",
                "after_max_attempts": "low_frequency",
                "channel": "email",
                "allow_channel_switch": False,
                "requires_approval": True,
            },
            auto_policy="prepare_referral", max_attempts=2,
        )
        self.conn.commit()
        original = TWS._generate_referral_draft
        TWS._generate_referral_draft = lambda conn, task_id: {
            "status": "failed",
            "failure_kind": "provider_error",
            "block_reason": "Selected model is at capacity",
            "outbox_id": None,
            "created_draft": False,
            "channel": "email",
            "provider_failure_persisted": True,
        }
        try:
            out = TWS.process_batch(
                1, mode="draft", draft_scope="existing_customer"
            )
        finally:
            TWS._generate_referral_draft = original
        self.assertEqual(out["selected"], 1)
        result = out["items"][0]["draft_mode"]
        self.assertEqual(result["action"], "provider_retry_scheduled")
        self.assertEqual(result["retry_attempt"], 1)
        task = self.conn.execute(
            """SELECT processing_state,next_worker_at,note
               FROM tasks WHERE id='TSK-REF-PROVIDER-RETRY'"""
        ).fetchone()
        self.assertEqual(task["processing_state"], "idle")
        self.assertTrue(task["next_worker_at"])
        self.assertIn("【转介Provider自动重试】第1次", task["note"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id='TSK-REF-PROVIDER-RETRY'"
            ).fetchone()[0],
            0,
        )

    def test_cadence_provider_no_send_decision_becomes_internal_review_not_repeat_due(self):
        self.add_task(
            "TSK-CAD-PROVIDER-DEFER",
            "第3-5天跟进：确认是否属于其采购/技术评估范围；不重复完整产品列表",
            note="【系统节奏任务 customer-cadence-v2】第3-5天 节点。",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.set_structured(
            "TSK-CAD-PROVIDER-DEFER", "no_reply_followup",
            {
                "on_reply": "analyze_reply",
                "on_no_reply": "prepare_followup",
                "on_bounce": "disable_bounced_contact",
                "after_max_attempts": "low_frequency",
                "channel": "email",
                "allow_channel_switch": False,
                "requires_approval": True,
            },
            auto_policy="prepare_followup", max_attempts=4,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,is_primary,is_do_not_send
               ) VALUES(
                 'CON-CAD-DEFER','CUS-TEST','Buyer','buyer@example.com',1,0
               )"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-CAD-PROVIDER-DEFER",
            outbox_id="EML-CAD-DEFER-ANCHOR",
            sent_at="2026-09-30 09:00:00",
        )
        original = TWS._generate_followup_draft
        TWS._generate_followup_draft = lambda conn, task_id: {
            "status": "needs_review",
            "summary": "客户自动回复要求按流程等待，目前不应继续催询。",
            "risk_flags": ["自动回复明确给出最长两个月的联系窗口；建议等待。", "missing_followup_body"],
            "outbox_id": None,
            "created_draft": False,
            "channel": "email",
        }
        try:
            out = TWS.process_batch(
                1, mode="draft", draft_scope="existing_customer"
            )
        finally:
            TWS._generate_followup_draft = original
        result = out["items"][0]["draft_mode"]
        self.assertEqual(result["action"], "provider_review_deferred")
        self.assertEqual(result["defer_days"], 60)
        source = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id='TSK-CAD-PROVIDER-DEFER'"
        ).fetchone()
        self.assertEqual(source["status"], "done")
        self.assertEqual(source["processing_state"], "done")
        child = self.conn.execute(
            """SELECT status,task_type,is_send,source_task_id,next_worker_at,action
               FROM tasks WHERE source_task_id='TSK-CAD-PROVIDER-DEFER'
               ORDER BY id DESC LIMIT 1"""
        ).fetchone()
        self.assertEqual(child["status"], "open")
        self.assertEqual(child["task_type"], "internal_review")
        self.assertEqual(child["is_send"], 0)
        self.assertTrue(child["next_worker_at"])
        self.assertIn("低频复核", child["action"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id='TSK-CAD-PROVIDER-DEFER' AND status='awaiting_approval'"
            ).fetchone()[0],
            0,
        )

    def test_legacy_no_reply_provider_no_value_refusal_retries_instead_of_low_frequency(self):
        self.add_task(
            "TSK-LEGACY-PROVIDER-DEFER",
            "若无回复，2026-10-01 14:00 后续跟进：有转介则新增联系人；无回复则继续联系人核验",
            note=(
                "【系统自动生成】本待办由上一条发送待办完成后创建。\n"
                "来源事件：EVT-LEGACY-DEFER\n"
                "后续分支】无回复则继续联系人核验，不跨渠道重复轰炸。"
            ),
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,is_primary,is_do_not_send
               ) VALUES(
                 'CON-LEGACY-DEFER','CUS-TEST','Buyer','buyer@example.com',1,0
               )"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-LEGACY-PROVIDER-DEFER",
            outbox_id="EML-LEGACY-DEFER-ANCHOR",
            sent_at="2026-09-30 09:00:00",
        )
        original = TWS._generate_followup_draft
        TWS._generate_followup_draft = lambda conn, task_id: {
            "status": "needs_review",
            "summary": "重复向同一联系人请求转介没有新增价值，应先内部核验采购/技术联系人。",
            "risk_flags": ["缺乏支持再次外发的新增依据", "missing_followup_body"],
            "outbox_id": None,
            "created_draft": False,
            "channel": "email",
        }
        try:
            out = TWS.process_batch(
                1, mode="draft", draft_scope="existing_customer"
            )
        finally:
            TWS._generate_followup_draft = original
        result = out["items"][0]["draft_mode"]
        self.assertEqual(out["items"][0]["inferred_task_type"], "no_reply_followup")
        self.assertEqual(result["action"], "provider_retry_scheduled")
        self.assertEqual(result["failure_kind"], "provider_content_policy")
        source = self.conn.execute(
            "SELECT status,processing_state,next_worker_at,note FROM tasks WHERE id='TSK-LEGACY-PROVIDER-DEFER'"
        ).fetchone()
        self.assertEqual(source["status"], "open")
        self.assertEqual(source["processing_state"], "idle")
        self.assertTrue(source["next_worker_at"])
        self.assertIn("【跟进Provider内容重试】", source["note"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE source_task_id='TSK-LEGACY-PROVIDER-DEFER' AND task_type='internal_review'"
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id='TSK-LEGACY-PROVIDER-DEFER' AND status='awaiting_approval'"
            ).fetchone()[0],
            0,
        )

    def test_repeated_product_review_schedules_real_repair_and_terminates_at_limit(self):
        tid="TSK-COPY-REPAIR"
        self.add_task(tid,"第7天跟进，不重复完整产品列表",
            note="【系统节奏任务 customer-cadence-v2】",kind="follow_up",
            due="2026-09-30 12:00:00",is_send=1)
        self.set_structured(tid,"no_reply_followup",{
            "on_reply":"analyze_reply","on_no_reply":"prepare_followup",
            "on_bounce":"disable_bounced_contact","after_max_attempts":"low_frequency",
            "channel":"email","requires_approval":True},
            auto_policy="prepare_followup",max_attempts=4)
        self.conn.execute("""INSERT INTO contacts(id,customer_id,name,email,is_primary,is_do_not_send)
              VALUES('CON-COPY','CUS-TEST','Buyer','buyer@example.com',1,0)""")
        self.conn.commit()
        self._seed_sent_email(tid,outbox_id="EML-COPY-ANCHOR",sent_at="2026-09-30 09:00:00")
        generated={"status":"needs_review","outbox_id":None,"created_draft":False,
                   "risk_flags":["repeated_product_list_in_followup"],"channel":"email",
                   "provider_payload":{"_followup_copy_repair":{"attempt":1}}}
        with patch.object(TWS,"_generate_followup_draft",return_value=generated) as call:
            out=TWS.process_batch(1,mode="draft",draft_scope="existing_customer")
            self.assertEqual(out["items"][0]["draft_mode"]["action"],"provider_retry_scheduled")
            self.assertEqual(call.call_count,1)
            task=dict(self.conn.execute("SELECT * FROM tasks WHERE id=?",(tid,)).fetchone())
            self.assertGreater(task["next_worker_at"],self.now.strftime("%Y-%m-%d %H:%M:%S"))
            self.assertEqual(task["processing_state"],"idle")
            TWS.process_batch(1,mode="draft",draft_scope="existing_customer")
            self.assertEqual(call.call_count,1)
        self.now+=datetime.timedelta(hours=3)
        exhausted={**generated,"provider_payload":{"_followup_copy_repair":{"attempt":3}}}
        with patch.object(TWS,"_generate_followup_draft",return_value=exhausted) as call:
            out=TWS.process_batch(1,mode="draft",draft_scope="existing_customer")
            self.assertIn("followup_copy_repair_exhausted",out["items"][0]["draft_mode"]["block_reason"])
            task=dict(self.conn.execute("SELECT * FROM tasks WHERE id=?",(tid,)).fetchone())
            self.assertEqual(task["processing_state"],"needs_human")
            self.assertIsNone(task["next_worker_at"])
            TWS.process_batch(1,mode="draft",draft_scope="existing_customer")
            self.assertEqual(call.call_count,1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox WHERE status='awaiting_approval'").fetchone()[0],0)

    def test_draft_mode_creates_only_awaiting_approval_first_touch_and_keeps_task_open(self):
        self.add_task(
            "TSK-DRAFT-FIRST",
            "首轮开发：发送邮件确认聚合物添加剂采购范围",
            kind="action",
            due="2026-09-30 12:00:00",
            is_send=1,
            note=(
                "agent_source=prospect:PRO-TASK-DRAFT:initial\n"
                "agent_channel=email\n"
                "Agent 自动准备到待审批；真实外发必须人工批准。"
            ),
        )
        original = TWS._generate_first_touch_draft

        def fake_first(conn, task_id):
            now = db.now_str()
            conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,task_id,to_addr,subject,body_text,
                     status,approval_status,content_hash,created_at,updated_at
                   ) VALUES(
                     'EML-DRAFT-FIRST','CUS-TEST',?,
                     'buyer@example.com','First touch','Body',
                     'awaiting_approval','awaiting_approval','first-hash',?,?
                   )""",
                (task_id, now, now),
            )
            return {
                "channel": "email",
                "candidate_id": "PRO-TASK-DRAFT",
                "outbox_id": "EML-DRAFT-FIRST",
                "created": True,
            }

        TWS._generate_first_touch_draft = fake_first
        try:
            out = TWS.process_batch(1, mode="draft")
        finally:
            TWS._generate_first_touch_draft = original
        self.assertEqual(out["summary"]["drafts_prepared"], 1)
        result = out["items"][0]["draft_mode"]
        self.assertEqual(result["action"], "created_awaiting_approval_draft")
        self.assertEqual(result["channel"], "email")
        self.assertEqual(result["candidate_id"], "PRO-TASK-DRAFT")
        self.assertFalse(result["approved"])
        self.assertFalse(result["scheduled"])
        self.assertFalse(result["sent"])
        row = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id='TSK-DRAFT-FIRST'"
        ).fetchone()
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["processing_state"], "awaiting_approval")
        draft = self.conn.execute(
            """SELECT status,approval_status,approved_at,scheduled_at,sent_at
               FROM email_outbox WHERE id='EML-DRAFT-FIRST'"""
        ).fetchone()
        self.assertEqual(draft["status"], "awaiting_approval")
        self.assertEqual(draft["approval_status"], "awaiting_approval")
        self.assertIsNone(draft["approved_at"])
        self.assertIsNone(draft["scheduled_at"])
        self.assertIsNone(draft["sent_at"])

    def test_draft_mode_first_touch_without_prospect_marker_fails_closed(self):
        self.add_task(
            "TSK-DRAFT-FIRST-OLD",
            "首轮开发：发送邮件确认聚合物添加剂采购范围",
            kind="action",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        out = TWS.process_batch(1, mode="draft")
        self.assertEqual(out["summary"]["drafts_prepared"], 0)
        result = out["items"][0]["draft_mode"]
        self.assertEqual(result["action"], "draft_blocked")
        self.assertEqual(result["block_reason"], "missing_prospect_source")
        row = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id='TSK-DRAFT-FIRST-OLD'"
        ).fetchone()
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["processing_state"], "deferred")

    def test_draft_mode_rejects_non_approval_gated_outbox(self):
        self.add_task(
            "TSK-DRAFT-BAD",
            "若无回复，准备一次简短邮件跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,is_primary,is_do_not_send
               ) VALUES(
                 'CON-DRAFT-BAD','CUS-TEST','Buyer','buyer@example.com',1,0
               )"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-DRAFT-BAD", outbox_id="EML-DRAFT-BAD-ANCHOR",
            sent_at="2026-09-30 09:00:00",
        )
        original = TWS._generate_followup_draft

        def fake_bad(conn, task_id):
            now = db.now_str()
            conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,contact_id,task_id,to_addr,subject,body_text,
                     status,approval_status,content_hash,created_at,updated_at
                   ) VALUES(
                     'EML-DRAFT-BAD','CUS-TEST','CON-DRAFT-BAD',?,
                     'buyer@example.com','Bad','Body',
                     'approved','approved','bad-hash',?,?
                   )""",
                (task_id, now, now),
            )
            return {
                "status": "generated",
                "outbox_id": "EML-DRAFT-BAD",
                "created_draft": True,
            }

        TWS._generate_followup_draft = fake_bad
        try:
            out = TWS.process_batch(1, mode="draft")
        finally:
            TWS._generate_followup_draft = original
        self.assertEqual(out["summary"]["drafts_prepared"], 0)
        self.assertEqual(out["items"][0]["draft_mode"]["action"], "error")
        self.assertIn(
            "non_approval_gated",
            out["items"][0]["draft_mode"]["reason"],
        )
        self.assertIsNone(self.conn.execute(
            "SELECT id FROM email_outbox WHERE id='EML-DRAFT-BAD'"
        ).fetchone())
        task = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id='TSK-DRAFT-BAD'"
        ).fetchone()
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["processing_state"], "error")

    def test_draft_mode_followup_provider_failure_persists_alert_and_needs_human(self):
        import email_followup_service as EFS

        self.add_task(
            "TSK-DRAFT-AI-FAIL",
            "若无回复，准备一次简短邮件跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,is_primary,is_do_not_send,
                 email_mx,verify_result
               ) VALUES(
                 'CON-DRAFT-AI-FAIL','CUS-TEST','Buyer','buyer@example.com',
                 1,0,1,'通过'
               )"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-DRAFT-AI-FAIL",
            outbox_id="EML-DRAFT-AI-FAIL-ANCHOR",
            sent_at="2026-09-30 09:00:00",
        )

        original = EFS.AIP.generate_followup
        def fail_provider(context):
            raise EFS.AIP.EmailAIError("Codex provider timed out after 90s")
        EFS.AIP.generate_followup = fail_provider
        try:
            out = TWS.process_batch(1, mode="draft")
        finally:
            EFS.AIP.generate_followup = original

        self.assertEqual(out["summary"]["drafts_prepared"], 0)
        result = out["items"][0]["draft_mode"]
        self.assertEqual(result["action"], "draft_blocked")
        self.assertEqual(result["failure_kind"], "provider_error")
        self.assertIn("timed out", result["block_reason"])
        task = self.conn.execute(
            """SELECT status,processing_state,claimed_by,lease_until
               FROM tasks WHERE id='TSK-DRAFT-AI-FAIL'"""
        ).fetchone()
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["processing_state"], "needs_human")
        self.assertIsNone(task["claimed_by"])
        self.assertIsNone(task["lease_until"])
        generation = self.conn.execute(
            """SELECT status,error,outbox_id
               FROM email_followup_generation
               WHERE task_id='TSK-DRAFT-AI-FAIL'"""
        ).fetchone()
        self.assertIsNotNone(generation)
        self.assertEqual(generation["status"], "failed")
        self.assertIn("timed out", generation["error"])
        self.assertIsNone(generation["outbox_id"])
        notice = self.conn.execute(
            """SELECT kind,severity,is_resolved,occurrence_count,body
               FROM crm_notifications
               WHERE dedupe_key='email-followup-ai:TSK-DRAFT-AI-FAIL'"""
        ).fetchone()
        self.assertIsNotNone(notice)
        self.assertEqual(notice["kind"], "agent_ai_failure")
        self.assertEqual(notice["severity"], "error")
        self.assertEqual(notice["is_resolved"], 0)
        self.assertEqual(notice["occurrence_count"], 1)
        self.assertIn("未创建新的发送草稿", notice["body"])
        # Only the already-sent anchor may exist; no replacement draft.
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id='TSK-DRAFT-AI-FAIL'"
            ).fetchone()[0],
            1,
        )

        second = TWS.process_batch(10, mode="draft")
        self.assertFalse(any(
            x["id"] == "TSK-DRAFT-AI-FAIL" for x in second["items"]
        ))
        notice2 = self.conn.execute(
            """SELECT occurrence_count FROM crm_notifications
               WHERE dedupe_key='email-followup-ai:TSK-DRAFT-AI-FAIL'"""
        ).fetchone()
        self.assertEqual(notice2["occurrence_count"], 1)

    def test_safe_write_main_recipient_bounce_routes_to_recovery_task(self):
        self.add_task(
            "TSK-BOUNCE-SRC",
            "若无回复，准备一次简短 email 跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,email_status,is_primary,is_fallback,
                 is_do_not_send,email_mx,verify_result
               ) VALUES
               ('CON-BAD','CUS-TEST','Old Buyer','buyer@example.com','bounce',0,0,1,0,'退信'),
               ('CON-FB','CUS-TEST','Fallback Buyer','fallback@example.com',NULL,0,1,0,1,'通过')"""
        )
        self.conn.commit()
        self._seed_sent_email("TSK-BOUNCE-SRC", outbox_id="EML-BOUNCE-SRC")
        self._seed_bounce(
            "TSK-BOUNCE-SRC",
            outbox_id="EML-BOUNCE-SRC",
            bounce_id="BNC-BOUNCE-SRC",
            fallback_contact_id="CON-FB",
        )

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 1)
        self.assertEqual(
            out["items"][0]["safe_write"]["action"],
            "routed_to_bounce_recovery",
        )
        source = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id='TSK-BOUNCE-SRC'"
        ).fetchone()
        self.assertEqual(source["status"], "done")
        self.assertEqual(source["processing_state"], "done")
        recovery = self.conn.execute(
            """SELECT * FROM tasks
               WHERE customer_id='CUS-TEST' AND status='open'
                 AND action LIKE '退信恢复:%'"""
        ).fetchone()
        self.assertIsNotNone(recovery)
        self.assertEqual(recovery["event_id"], "EVT-BNC-BOUNCE-SRC")
        self.assertEqual(recovery["kind"], "follow_up")
        self.assertEqual(recovery["is_send"], 1)
        self.assertIn("fallback@example.com", recovery["note"])
        self.assertIn("原退信地址永久禁发", recovery["note"])
        self.assertEqual(recovery["task_type"], "bounce_recovery")
        self.assertEqual(recovery["rule_version"], "task-rule-v1")
        self.assertEqual(recovery["trigger_type"], "bounce")
        self.assertEqual(recovery["source_task_id"], "TSK-BOUNCE-SRC")
        self.assertEqual(recovery["auto_policy"], "prepare_referral")
        self.assertEqual(recovery["requires_approval"], 1)

        import email_followup_service as EFS
        calls = []
        original = EFS.generate_for_task
        EFS.generate_for_task = lambda conn, task_id, **kwargs: calls.append(
            (task_id, kwargs)
        ) or {"status": "blocked", "block_reason": "test_stop"}
        try:
            TWS._generate_bounce_recovery_draft(self.conn, recovery["id"])
        finally:
            EFS.generate_for_task = original
        self.assertEqual(calls[0][0], recovery["id"])
        self.assertEqual(calls[0][1]["preferred_contact_id"], "CON-FB")

    def test_safe_write_bounce_step6_researches_once_and_gates_pending_candidate(self):
        self.add_task(
            "TSK-BOUNCE-NOFB",
            "若无回复，准备一次简短 email 跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,email_status,is_primary,is_fallback,
                 is_do_not_send,email_mx,verify_result
               ) VALUES(
                 'CON-BAD2','CUS-TEST','Old Buyer','buyer@example.com','bounce',0,0,1,0,'退信'
               )"""
        )
        self.conn.commit()
        self._seed_sent_email("TSK-BOUNCE-NOFB", outbox_id="EML-BOUNCE-NOFB")
        self._seed_bounce(
            "TSK-BOUNCE-NOFB",
            outbox_id="EML-BOUNCE-NOFB",
            bounce_id="BNC-BOUNCE-NOFB",
        )
        first = TWS.process_batch(1, mode="safe_write")
        recovery_id = first["items"][0]["safe_write"]["recovery_task_id"]

        original = TWS.CRS.research_customer_contacts
        calls = []
        def fake_research(conn, customer_id):
            calls.append(customer_id)
            conn.execute(
                """INSERT INTO contacts(
                     id,customer_id,name,role,role_class,email,is_primary,is_fallback,
                     is_do_not_send,source,verify_result,verify_note
                   ) VALUES(
                     'CON-BOUNCE-CAND',?,'New Buyer','Procurement Manager','采购',
                     'newbuyer@example.com',0,0,1,
                     'Agent官网研究:https://example.com/contact','待核验',
                     'Agent官网研究候选；自动核验通过前禁止外发'
                   )""",
                (customer_id,),
            )
            return {
                "ok": True,
                "status": "contact_found",
                "created_count": 1,
                "existing_count": 0,
                "conflict_count": 0,
                "created": [{"id": "CON-BOUNCE-CAND"}],
                "existing": [],
                "conflicts": [],
                "skipped": [],
            }
        TWS.CRS.research_customer_contacts = fake_research
        try:
            second = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.CRS.research_customer_contacts = original

        self.assertEqual(second["summary"]["safe_writes_executed"], 1)
        result = second["items"][0]["safe_write"]
        self.assertEqual(result["action"], "gated_bounce_recovery")
        self.assertEqual(result["candidate_contact_ids"], ["CON-BOUNCE-CAND"])
        self.assertEqual(calls, ["CUS-TEST"])
        recovery = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id=?",
            (recovery_id,),
        ).fetchone()
        self.assertEqual(recovery["status"], "open")
        self.assertEqual(recovery["processing_state"], "needs_human")
        candidate = self.conn.execute(
            """SELECT verify_result,is_do_not_send,source
               FROM contacts WHERE id='CON-BOUNCE-CAND'"""
        ).fetchone()
        self.assertEqual(candidate["verify_result"], "待核验")
        self.assertEqual(candidate["is_do_not_send"], 1)
        self.assertTrue(candidate["source"].startswith("Agent官网研究:"))
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id=?",
                (recovery_id,),
            ).fetchone()[0],
            0,
        )
        notice = self.conn.execute(
            """SELECT kind,is_resolved,body FROM crm_notifications
               WHERE dedupe_key=?""",
            (f"task-worker-bounce-recovery:{recovery_id}",),
        ).fetchone()
        self.assertEqual(notice["kind"], "bounce_recovery_gate")
        self.assertEqual(notice["is_resolved"], 0)
        self.assertIn("new_contact_research_completed", notice["body"])
        self.assertIn("created=1", notice["body"])
        self.assertIn("已发现待核验联系人", notice["body"])

    def test_safe_write_bounce_step6_no_candidate_still_gates_without_outbox(self):
        self.add_task(
            "TSK-BOUNCE-RESEARCH-EMPTY",
            "若无回复，准备一次简短 email 跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,email_status,is_primary,is_fallback,
                 is_do_not_send,email_mx,verify_result
               ) VALUES(
                 'CON-BAD-EMPTY','CUS-TEST','Old Buyer','buyer@example.com','bounce',0,0,1,0,'退信'
               )"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-BOUNCE-RESEARCH-EMPTY",
            outbox_id="EML-BOUNCE-RESEARCH-EMPTY",
        )
        self._seed_bounce(
            "TSK-BOUNCE-RESEARCH-EMPTY",
            outbox_id="EML-BOUNCE-RESEARCH-EMPTY",
            bounce_id="BNC-BOUNCE-RESEARCH-EMPTY",
        )
        first = TWS.process_batch(1, mode="safe_write")
        recovery_id = first["items"][0]["safe_write"]["recovery_task_id"]

        original = TWS.CRS.research_customer_contacts
        calls = []
        def empty_research(conn, customer_id):
            calls.append(customer_id)
            return {
                "ok": True,
                "status": "no_contact_found",
                "created_count": 0,
                "existing_count": 0,
                "conflict_count": 0,
                "created": [],
                "existing": [],
                "conflicts": [],
                "skipped": [],
            }
        TWS.CRS.research_customer_contacts = empty_research
        try:
            second = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.CRS.research_customer_contacts = original

        result = second["items"][0]["safe_write"]
        self.assertEqual(result["action"], "bounce_recovery_auto_wait")
        self.assertEqual(result["candidate_contact_ids"], [])
        self.assertFalse(result["requires_human"])
        self.assertEqual(calls, ["CUS-TEST"])
        recovery = self.conn.execute(
            "SELECT status,processing_state,due_date,next_worker_at,note FROM tasks WHERE id=?",
            (recovery_id,),
        ).fetchone()
        self.assertEqual(recovery["status"], "open")
        self.assertEqual(recovery["processing_state"], "idle")
        self.assertEqual(recovery["due_date"], recovery["next_worker_at"])
        self.assertIn("【退信恢复自动等待】", recovery["note"])
        notice = self.conn.execute(
            """SELECT is_resolved FROM crm_notifications
               WHERE dedupe_key=?""",
            (f"task-worker-bounce-recovery:{recovery_id}",),
        ).fetchone()
        self.assertTrue(notice is None or notice["is_resolved"] == 1)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id=?",
                (recovery_id,),
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM whatsapp_outbox WHERE task_id=?",
                (recovery_id,),
            ).fetchone()[0],
            0,
        )

    def test_safe_write_bounce_step2_verifies_stored_official_general_email(self):
        self.conn.execute(
            "UPDATE customers SET domain='example.com' WHERE id='CUS-TEST'"
        )
        self.add_task(
            "TSK-BOUNCE-GENERAL",
            "若无回复，准备一次简短 email 跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,email_type,email_status,is_primary,is_fallback,
                 is_do_not_send,email_mx,verify_result,verify_note,source,role_class
               ) VALUES(
                 'CON-BAD-G','CUS-TEST','Old Buyer','buyer@example.com','named','bounce',0,0,
                 1,0,'退信','永久退信','manual','采购'
               ),
               (
                 'CON-GENERAL','CUS-TEST',NULL,'info@example.com','general',NULL,0,0,
                 1,NULL,'待核验','Agent官网研究候选；自动核验通过前禁止外发',
                 'Agent官网研究:https://example.com/contact','general'
               )"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-BOUNCE-GENERAL", outbox_id="EML-BOUNCE-GENERAL"
        )
        self._seed_bounce(
            "TSK-BOUNCE-GENERAL",
            outbox_id="EML-BOUNCE-GENERAL",
            bounce_id="BNC-BOUNCE-GENERAL",
        )

        first = TWS.process_batch(1, mode="safe_write")
        recovery_id = first["items"][0]["safe_write"]["recovery_task_id"]

        original_check = TWS.EC.check
        original_research = TWS.CRS.research_customer_contacts
        research_calls = []
        TWS.EC.check = lambda email, check_mx=True: {
            "email": email,
            "mx_status": "ok",
            "mx_records": ["mx.example.com"],
            "result": "通过",
            "note": "MX 可达",
        }
        def forbidden_research(conn, customer_id):
            research_calls.append(customer_id)
            raise AssertionError("P3.1 step 2 must not crawl/research website")
        TWS.CRS.research_customer_contacts = forbidden_research
        try:
            second = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.EC.check = original_check
            TWS.CRS.research_customer_contacts = original_research

        result = second["items"][0]["safe_write"]
        self.assertEqual(result["action"], "bounce_fallback_ready")
        self.assertEqual(result["fallback_contact_id"], "CON-GENERAL")
        self.assertEqual(
            result["general_email_rule"], "official-general-email-v1"
        )
        self.assertEqual(
            result["general_email_verification"][0]["result"], "通过"
        )
        self.assertEqual(research_calls, [])

        contact = self.conn.execute(
            """SELECT email_mx,verify_result,is_do_not_send
               FROM contacts WHERE id='CON-GENERAL'"""
        ).fetchone()
        self.assertEqual(contact["email_mx"], 1)
        self.assertEqual(contact["verify_result"], "通过")
        self.assertEqual(contact["is_do_not_send"], 0)

        task = self.conn.execute(
            "SELECT kind,is_send,status,processing_state FROM tasks WHERE id=?",
            (recovery_id,),
        ).fetchone()
        self.assertEqual(task["kind"], "follow_up")
        self.assertEqual(task["is_send"], 1)
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["processing_state"], "idle")

        bounce = self.conn.execute(
            """SELECT fallback_contact_id FROM email_bounces
               WHERE id='BNC-BOUNCE-GENERAL'"""
        ).fetchone()
        self.assertEqual(bounce["fallback_contact_id"], "CON-GENERAL")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id=?",
                (recovery_id,),
            ).fetchone()[0],
            0,
        )

    def test_safe_write_bounce_step3_verifies_stored_procurement_before_sales(self):
        self.conn.execute(
            "UPDATE customers SET domain='example.com' WHERE id='CUS-TEST'"
        )
        self.add_task(
            "TSK-BOUNCE-BUSINESS",
            "若无回复，准备一次简短 email 跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,email_type,email_status,is_primary,is_fallback,
                 is_do_not_send,email_mx,verify_result,verify_note,source,role_class
               ) VALUES(
                 'CON-BAD-B','CUS-TEST','Old Buyer','buyer@example.com','named','bounce',0,0,
                 1,0,'退信','永久退信','manual','采购'
               ),
               (
                 'CON-SALES-B','CUS-TEST',NULL,'sales@example.com','general',NULL,0,0,
                 0,NULL,NULL,NULL,
                 'Prospect Discovery / company_contact_page','sales_referral'
               ),
               (
                 'CON-PROC-B','CUS-TEST',NULL,'procurement@example.com','general',NULL,0,0,
                 0,NULL,NULL,NULL,
                 'Prospect Discovery / company_contact_page','采购'
               )"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-BOUNCE-BUSINESS", outbox_id="EML-BOUNCE-BUSINESS"
        )
        self._seed_bounce(
            "TSK-BOUNCE-BUSINESS",
            outbox_id="EML-BOUNCE-BUSINESS",
            bounce_id="BNC-BOUNCE-BUSINESS",
        )

        first = TWS.process_batch(1, mode="safe_write")
        recovery_id = first["items"][0]["safe_write"]["recovery_task_id"]

        original_check = TWS.EC.check
        original_research = TWS.CRS.research_customer_contacts
        checked = []
        research_calls = []
        def fake_check(email, check_mx=True):
            checked.append(email)
            return {
                "email": email,
                "mx_status": "ok",
                "mx_records": ["mx.example.com"],
                "result": "通过",
                "note": "MX 可达",
            }
        TWS.EC.check = fake_check
        def forbidden_research(conn, customer_id):
            research_calls.append(customer_id)
            raise AssertionError("P3.1 step 3 must not crawl/research website")
        TWS.CRS.research_customer_contacts = forbidden_research
        try:
            second = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.EC.check = original_check
            TWS.CRS.research_customer_contacts = original_research

        result = second["items"][0]["safe_write"]
        self.assertEqual(result["action"], "bounce_fallback_ready")
        self.assertEqual(result["fallback_contact_id"], "CON-PROC-B")
        self.assertEqual(
            result["business_email_rule"], "official-business-email-v1"
        )
        self.assertEqual(checked, ["procurement@example.com"])
        self.assertEqual(research_calls, [])

        proc = self.conn.execute(
            """SELECT email_mx,verify_result,is_do_not_send
               FROM contacts WHERE id='CON-PROC-B'"""
        ).fetchone()
        self.assertEqual(proc["email_mx"], 1)
        self.assertEqual(proc["verify_result"], "通过")
        self.assertEqual(proc["is_do_not_send"], 0)

        sales = self.conn.execute(
            """SELECT email_mx,verify_result
               FROM contacts WHERE id='CON-SALES-B'"""
        ).fetchone()
        self.assertIsNone(sales["email_mx"])
        self.assertIsNone(sales["verify_result"])

        task = self.conn.execute(
            "SELECT kind,is_send,status,processing_state FROM tasks WHERE id=?",
            (recovery_id,),
        ).fetchone()
        self.assertEqual(task["kind"], "follow_up")
        self.assertEqual(task["is_send"], 1)
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["processing_state"], "idle")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id=?",
                (recovery_id,),
            ).fetchone()[0],
            0,
        )

    def test_safe_write_bounce_step4_activates_accepted_whatsapp_without_outbox(self):
        self.add_task(
            "TSK-BOUNCE-WA",
            "若无回复，准备一次简短 email 跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,whatsapp,email_status,is_primary,is_fallback,
                 is_do_not_send,verify_result,role_class
               ) VALUES(
                 'CON-BAD-WA','CUS-TEST','Old Buyer','buyer@example.com',NULL,'bounce',0,0,
                 1,'退信','采购'
               ),
               (
                 'CON-WA-FB','CUS-TEST','WA Buyer',NULL,'+15551234567',NULL,0,1,
                 0,NULL,'采购'
               )"""
        )
        self.conn.execute(
            """INSERT INTO whatsapp_inbound(
                 id,phone_e164,message_key,direction,timestamp_text,message_type,
                 body,match_status,customer_id,contact_id,created_at,updated_at
               ) VALUES(
                 'WIN-WA-FB','+15551234567','msg-wa-fb','inbound',
                 '2026-09-30 11:00:00','text','hello','imported',
                 'CUS-TEST','CON-WA-FB','2026-09-30 11:00:00','2026-09-30 11:00:00'
               )"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-BOUNCE-WA", outbox_id="EML-BOUNCE-WA"
        )
        self._seed_bounce(
            "TSK-BOUNCE-WA",
            outbox_id="EML-BOUNCE-WA",
            bounce_id="BNC-BOUNCE-WA",
        )

        first = TWS.process_batch(1, mode="safe_write")
        recovery_id = first["items"][0]["safe_write"]["recovery_task_id"]
        second = TWS.process_batch(1, mode="safe_write")

        result = second["items"][0]["safe_write"]
        self.assertEqual(result["action"], "bounce_whatsapp_ready")
        self.assertEqual(result["channel"], "whatsapp")
        self.assertEqual(result["fallback_contact_id"], "CON-WA-FB")
        self.assertEqual(result["fallback_whatsapp"], "+15551234567")
        self.assertEqual(
            result["accepted_whatsapp_rule"], "accepted-whatsapp-v1"
        )
        self.assertEqual(
            result["accepted_whatsapp_evidence"]["kind"], "imported_inbound"
        )

        task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (recovery_id,)
        ).fetchone())
        self.assertEqual(task["kind"], "follow_up")
        self.assertEqual(task["is_send"], 1)
        self.assertEqual(task["auto_policy"], "prepare_whatsapp")
        self.assertEqual(task["requires_approval"], 1)
        self.assertEqual(task["processing_state"], "idle")
        policy = TRP.policy_snapshot(task["policy_json"])
        self.assertTrue(policy["valid"])
        self.assertEqual(policy["policy"]["channel"], "whatsapp")
        self.assertTrue(policy["policy"]["requires_approval"])

        shadow_context = TWS.load_task_context(self.conn, recovery_id)
        classification = TWS.classify_task(shadow_context["task"])
        facts = TWS.evaluate_task_facts(shadow_context, classification)
        plan = TWS.plan_task_action(shadow_context, classification, facts)
        self.assertEqual(
            plan["action"], "would_prepare_bounce_recovery_whatsapp_draft"
        )
        self.assertTrue(plan["requires_provider"])

        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM whatsapp_outbox WHERE task_id=?",
                (recovery_id,),
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id=?",
                (recovery_id,),
            ).fetchone()[0],
            0,
        )
        bounce = self.conn.execute(
            """SELECT fallback_contact_id FROM email_bounces
               WHERE id='BNC-BOUNCE-WA'"""
        ).fetchone()
        self.assertEqual(bounce["fallback_contact_id"], "CON-WA-FB")

    def test_draft_mode_bounce_email_provider_creates_fresh_awaiting_approval_draft(self):
        import email_followup_service as EFS

        self.add_task(
            "TSK-BOUNCE-EMAIL-DRAFT",
            "若无回复，准备一次简短 email 跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,email_status,is_primary,is_fallback,
                 is_do_not_send,email_mx,verify_result,role_class
               ) VALUES
               ('CON-BAD-ED','CUS-TEST','Old Buyer','buyer@example.com','bounce',0,0,1,0,'退信','采购'),
               ('CON-FB-ED','CUS-TEST','Fallback Buyer','fallback@example.com',NULL,0,1,0,1,'通过','采购')"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-BOUNCE-EMAIL-DRAFT",
            outbox_id="EML-BOUNCE-EMAIL-DRAFT",
        )
        self._seed_bounce(
            "TSK-BOUNCE-EMAIL-DRAFT",
            outbox_id="EML-BOUNCE-EMAIL-DRAFT",
            bounce_id="BNC-BOUNCE-EMAIL-DRAFT",
            fallback_contact_id="CON-FB-ED",
        )
        first = TWS.process_batch(1, mode="safe_write")
        recovery_id = first["items"][0]["safe_write"]["recovery_task_id"]

        old_generate = EFS.AIP.generate_followup
        EFS.AIP.generate_followup = lambda context: {
            "summary": "原邮箱退信后向备用联系人发起简洁转介确认。",
            "focus_products": [],
            "suggested_subject": "Re: Polymer additive sourcing contact",
            "suggested_body": (
                "Dear Fallback Buyer,\n\n"
                "I’m Alex Li from Qingdao Luoke Chemical in Qingdao, China. "
                "I tried another company email, but it was not deliverable. "
                "Could you please let me know whether you handle polymer additive sourcing, "
                "or point me to the right colleague?"
            ),
            "confidence": 0.91,
            "risk_flags": [],
        }
        try:
            drafted = TWS.process_batch(1, mode="draft")
        finally:
            EFS.AIP.generate_followup = old_generate

        self.assertEqual(drafted["summary"]["drafts_prepared"], 1)
        result = drafted["items"][0]["draft_mode"]
        self.assertEqual(result["action"], "created_awaiting_approval_draft")
        self.assertEqual(result["channel"], "email")
        self.assertEqual(result["fallback_contact_id"], "CON-FB-ED")
        self.assertFalse(result["approved"])
        self.assertFalse(result["scheduled"])
        self.assertFalse(result["sent"])

        row = self.conn.execute(
            """SELECT * FROM email_outbox WHERE task_id=?""",
            (recovery_id,),
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "awaiting_approval")
        self.assertEqual(row["approval_status"], "awaiting_approval")
        self.assertEqual(row["contact_id"], "CON-FB-ED")
        self.assertEqual(row["to_addr"], "fallback@example.com")
        self.assertNotRegex(row["subject"], r"(?i)^\s*re\s*:")
        self.assertNotIn("buyer@example.com", row["to_addr"])
        self.assertIsNone(row["approved_at"])
        self.assertIsNone(row["scheduled_at"])
        self.assertIsNone(row["sent_at"])

        generation = self.conn.execute(
            """SELECT status,contact_id,outbox_id FROM email_followup_generation
               WHERE task_id=?""",
            (recovery_id,),
        ).fetchone()
        self.assertEqual(generation["status"], "generated")
        self.assertEqual(generation["contact_id"], "CON-FB-ED")
        self.assertEqual(generation["outbox_id"], row["id"])
        task = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id=?",
            (recovery_id,),
        ).fetchone()
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["processing_state"], "awaiting_approval")

    def test_draft_mode_bounce_whatsapp_provider_creates_awaiting_approval_only(self):
        import agent_work_service as AWS
        import email_ai_provider as AIP

        self.add_task(
            "TSK-BOUNCE-WA-DRAFT",
            "若无回复，准备一次简短 email 跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,whatsapp,email_status,is_primary,is_fallback,
                 is_do_not_send,verify_result,role_class
               ) VALUES(
                 'CON-BAD-WAD','CUS-TEST','Old Buyer','buyer@example.com',NULL,'bounce',0,0,
                 1,'退信','采购'
               ),
               (
                 'CON-WA-DRAFT','CUS-TEST','WA Buyer',NULL,'+15557654321',NULL,0,1,
                 0,NULL,'采购'
               )"""
        )
        self.conn.execute(
            """INSERT INTO whatsapp_inbound(
                 id,phone_e164,message_key,direction,timestamp_text,message_type,
                 body,match_status,customer_id,contact_id,created_at,updated_at
               ) VALUES(
                 'WIN-WA-DRAFT','+15557654321','msg-wa-draft','inbound',
                 '2026-09-30 11:00:00','text','hello','imported',
                 'CUS-TEST','CON-WA-DRAFT','2026-09-30 11:00:00','2026-09-30 11:00:00'
               )"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-BOUNCE-WA-DRAFT", outbox_id="EML-BOUNCE-WA-DRAFT"
        )
        self._seed_bounce(
            "TSK-BOUNCE-WA-DRAFT",
            outbox_id="EML-BOUNCE-WA-DRAFT",
            bounce_id="BNC-BOUNCE-WA-DRAFT",
        )

        first = TWS.process_batch(1, mode="safe_write")
        recovery_id = first["items"][0]["safe_write"]["recovery_task_id"]
        second = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(
            second["items"][0]["safe_write"]["action"],
            "bounce_whatsapp_ready",
        )

        old_status = AIP.provider_status
        old_generate = AIP.generate_bounce_recovery_whatsapp
        old_timing = AWS._safe_send_time
        AIP.provider_status = lambda: {
            "configured": True,
            "mode": "fake",
            "model": "test-model",
            "effective_model": "test-model",
        }
        AIP.generate_bounce_recovery_whatsapp = lambda context: {
            "summary": "退信后向已确认 WhatsApp 联系人请求转介。",
            "suggested_next_step": "人工审批后发送。",
            "suggested_message": (
                "Hi WA Buyer, I’m Alex Li from Qingdao Luoke Chemical. "
                "I tried to reach your company by email, but that address was not deliverable. "
                "Could you please let me know who handles polymer additive sourcing?"
            ),
            "confidence": 0.91,
            "risk_flags": [],
        }
        AWS._safe_send_time = lambda customer, channel: {
            "send_at_beijing": "2099-01-01 10:30",
            "note": "test",
        }
        try:
            drafted = TWS.process_batch(1, mode="draft")
        finally:
            AIP.provider_status = old_status
            AIP.generate_bounce_recovery_whatsapp = old_generate
            AWS._safe_send_time = old_timing

        self.assertEqual(drafted["summary"]["drafts_prepared"], 1)
        result = drafted["items"][0]["draft_mode"]
        self.assertEqual(result["action"], "created_awaiting_approval_draft")
        self.assertEqual(result["channel"], "whatsapp")
        self.assertEqual(result["fallback_contact_id"], "CON-WA-DRAFT")
        self.assertFalse(result["approved"])
        self.assertFalse(result["scheduled"])
        self.assertFalse(result["sent"])

        row = self.conn.execute(
            """SELECT * FROM whatsapp_outbox
               WHERE task_id=?""",
            (recovery_id,),
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "awaiting_approval")
        self.assertEqual(row["approval_status"], "awaiting_approval")
        self.assertEqual(row["contact_id"], "CON-WA-DRAFT")
        self.assertEqual(row["ai_prompt_version"], "bounce-recovery-whatsapp-v1")
        self.assertIn("polymer additive sourcing", row["message"])
        self.assertIsNone(row["approved_at"])
        self.assertIsNone(row["scheduled_at"])
        self.assertIsNone(row["executed_at"])
        task = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id=?",
            (recovery_id,),
        ).fetchone()
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["processing_state"], "awaiting_approval")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id=?",
                (recovery_id,),
            ).fetchone()[0],
            0,
        )

    def test_draft_mode_bounce_email_cap_blocks_before_provider_and_waits_for_capacity(self):
        import email_followup_service as EFS

        self.add_task(
            "TSK-BOUNCE-EMAIL-CAP",
            "若无回复，准备一次简短 email 跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,email_status,is_primary,is_fallback,
                 is_do_not_send,email_mx,verify_result,role_class
               ) VALUES
               ('CON-BAD-ECAP','CUS-TEST','Old Buyer','buyer@example.com','bounce',0,0,1,0,'退信','采购'),
               ('CON-FB-ECAP','CUS-TEST','Fallback Buyer','fallback@example.com',NULL,0,1,0,1,'通过','采购')"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-BOUNCE-EMAIL-CAP",
            outbox_id="EML-BOUNCE-EMAIL-CAP",
        )
        self._seed_bounce(
            "TSK-BOUNCE-EMAIL-CAP",
            outbox_id="EML-BOUNCE-EMAIL-CAP",
            bounce_id="BNC-BOUNCE-EMAIL-CAP",
            fallback_contact_id="CON-FB-ECAP",
        )
        first = TWS.process_batch(1, mode="safe_write")
        recovery_id = first["items"][0]["safe_write"]["recovery_task_id"]

        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-TWS-CAP-HOLDER','Budget Holder','跟进中',?,?)""",
            (now, now),
        )
        for i in range(10):
            self.conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,to_addr,subject,body_text,status,approval_status,
                     content_hash,created_at,updated_at
                   ) VALUES(?,?,?,?,?,'awaiting_approval','awaiting_approval',?,?,?)""",
                (
                    f"EML-TWS-CAP-{i}", "CUS-TWS-CAP-HOLDER", f"cap{i}@example.com",
                    "cap", "body", f"tws-email-cap-{i}", now, now,
                ),
            )
        self.conn.commit()

        old_generate = EFS.AIP.generate_followup
        EFS.AIP.generate_followup = lambda context: (_ for _ in ()).throw(
            AssertionError("follow-up Provider must not run while approval cap is full")
        )
        try:
            drafted = TWS.process_batch(1, mode="draft")
        finally:
            EFS.AIP.generate_followup = old_generate

        self.assertEqual(drafted["summary"]["drafts_prepared"], 0)
        result = drafted["items"][0]["draft_mode"]
        self.assertEqual(result["action"], "draft_blocked")
        self.assertEqual(result["generation_status"], "blocked")
        self.assertTrue(result["block_reason"].startswith("approval_cap_reached:"))
        task = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id=?",
            (recovery_id,),
        ).fetchone()
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["processing_state"], "awaiting_capacity")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id=?",
                (recovery_id,),
            ).fetchone()[0],
            0,
        )
        generation = self.conn.execute(
            "SELECT status,block_reason FROM email_followup_generation WHERE task_id=?",
            (recovery_id,),
        ).fetchone()
        self.assertEqual(generation["status"], "blocked")
        self.assertTrue(generation["block_reason"].startswith("approval_cap_reached:"))
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM crm_notifications WHERE dedupe_key=?",
                (f"email-followup-ai:{recovery_id}",),
            ).fetchone()[0],
            0,
        )

    def test_draft_mode_bounce_whatsapp_cap_waits_then_resumes_after_slot_release(self):
        import agent_work_service as AWS
        import email_ai_provider as AIP

        self.add_task(
            "TSK-BOUNCE-WA-CAP",
            "若无回复，准备一次简短 email 跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,whatsapp,email_status,is_primary,is_fallback,
                 is_do_not_send,verify_result,role_class
               ) VALUES(
                 'CON-BAD-WACAP','CUS-TEST','Old Buyer','buyer@example.com',NULL,'bounce',0,0,
                 1,'退信','采购'
               ),(
                 'CON-WA-CAP','CUS-TEST','WA Buyer',NULL,'+15552345678',NULL,0,1,
                 0,NULL,'采购'
               )"""
        )
        self.conn.execute(
            """INSERT INTO whatsapp_inbound(
                 id,phone_e164,message_key,direction,timestamp_text,message_type,
                 body,match_status,customer_id,contact_id,created_at,updated_at
               ) VALUES(
                 'WIN-WA-CAP','+15552345678','msg-wa-cap','inbound',
                 '2026-09-30 11:00:00','text','hello','imported',
                 'CUS-TEST','CON-WA-CAP','2026-09-30 11:00:00','2026-09-30 11:00:00'
               )"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-BOUNCE-WA-CAP", outbox_id="EML-BOUNCE-WA-CAP"
        )
        self._seed_bounce(
            "TSK-BOUNCE-WA-CAP",
            outbox_id="EML-BOUNCE-WA-CAP",
            bounce_id="BNC-BOUNCE-WA-CAP",
        )
        first = TWS.process_batch(1, mode="safe_write")
        recovery_id = first["items"][0]["safe_write"]["recovery_task_id"]
        second = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(
            second["items"][0]["safe_write"]["action"],
            "bounce_whatsapp_ready",
        )

        now = db.now_str()
        for i in range(8):
            self.conn.execute(
                """INSERT INTO whatsapp_outbox(
                     id,customer_id,recipient_name,phone_e164,message,send_at_beijing,
                     mode,status,approval_status,content_hash,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,'auto_send','awaiting_approval','awaiting_approval',?,?,?)""",
                (
                    f"WAO-TWS-CAP-{i}", "CUS-TEST", "Budget Buyer",
                    f"+15553400{i:03d}", "hello", "2099-01-01 10:00",
                    f"tws-wa-cap-{i}", now, now,
                ),
            )
        self.conn.commit()

        old_status = AIP.provider_status
        AIP.provider_status = lambda: (_ for _ in ()).throw(
            AssertionError("WA Provider must not run while approval cap is full")
        )
        try:
            blocked = TWS.process_batch(1, mode="draft")
        finally:
            AIP.provider_status = old_status

        self.assertEqual(blocked["summary"]["drafts_prepared"], 0)
        blocked_result = blocked["items"][0]["draft_mode"]
        self.assertEqual(blocked_result["generation_status"], "approval_cap_reached")
        self.assertEqual(blocked_result["block_reason"], "approval_cap_reached")
        task = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id=?",
            (recovery_id,),
        ).fetchone()
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["processing_state"], "awaiting_capacity")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM whatsapp_outbox WHERE task_id=?",
                (recovery_id,),
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM crm_notifications WHERE dedupe_key=?",
                (f"bounce-recovery-wa-ai:{recovery_id}",),
            ).fetchone()[0],
            0,
        )

        self.conn.execute(
            "UPDATE whatsapp_outbox SET status='cancelled' WHERE id='WAO-TWS-CAP-0'"
        )
        self.conn.commit()

        old_status = AIP.provider_status
        old_generate = AIP.generate_bounce_recovery_whatsapp
        old_timing = AWS._safe_send_time
        AIP.provider_status = lambda: {
            "configured": True,
            "mode": "fake",
            "model": "test-model",
            "effective_model": "test-model",
        }
        AIP.generate_bounce_recovery_whatsapp = lambda context: {
            "summary": "退信后向已确认 WhatsApp 联系人请求转介。",
            "suggested_next_step": "人工审批后发送。",
            "suggested_message": (
                "Hi WA Buyer, I’m Alex Li from Qingdao Luoke Chemical. "
                "Could you please let me know who handles polymer additive sourcing?"
            ),
            "confidence": 0.91,
            "risk_flags": [],
        }
        AWS._safe_send_time = lambda customer, channel: {
            "send_at_beijing": "2099-01-01 10:30",
            "note": "test",
        }
        try:
            resumed = TWS.process_batch(1, mode="draft")
        finally:
            AIP.provider_status = old_status
            AIP.generate_bounce_recovery_whatsapp = old_generate
            AWS._safe_send_time = old_timing

        self.assertEqual(resumed["summary"]["drafts_prepared"], 1)
        resumed_result = resumed["items"][0]["draft_mode"]
        self.assertEqual(resumed_result["action"], "created_awaiting_approval_draft")
        row = self.conn.execute(
            "SELECT status,approval_status FROM whatsapp_outbox WHERE task_id=?",
            (recovery_id,),
        ).fetchone()
        self.assertEqual(row["status"], "awaiting_approval")
        self.assertEqual(row["approval_status"], "awaiting_approval")
        task = self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id=?",
            (recovery_id,),
        ).fetchone()
        self.assertEqual(task["processing_state"], "awaiting_approval")

    def test_bounce_whatsapp_draft_respects_lifecycle_pause_before_provider(self):
        import email_ai_provider as AIP

        self.add_task(
            "TSK-BOUNCE-WA-LIFE",
            "若无回复，准备一次简短 email 跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,whatsapp,email_status,is_primary,is_fallback,
                 is_do_not_send,verify_result,role_class
               ) VALUES(
                 'CON-BAD-WAL','CUS-TEST','Old Buyer','buyer@example.com',NULL,
                 'bounce',0,0,1,'退信','采购'
               ),
               (
                 'CON-WA-LIFE','CUS-TEST','WA Buyer',NULL,'+15553456789',
                 NULL,0,1,0,NULL,'采购'
               )"""
        )
        self.conn.execute(
            """INSERT INTO whatsapp_inbound(
                 id,phone_e164,message_key,direction,timestamp_text,message_type,
                 body,match_status,customer_id,contact_id,created_at,updated_at
               ) VALUES(
                 'WIN-WA-LIFE','+15553456789','msg-wa-life','inbound',
                 '2026-09-30 11:00:00','text','hello','imported',
                 'CUS-TEST','CON-WA-LIFE',
                 '2026-09-30 11:00:00','2026-09-30 11:00:00'
               )"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-BOUNCE-WA-LIFE", outbox_id="EML-BOUNCE-WA-LIFE"
        )
        self._seed_bounce(
            "TSK-BOUNCE-WA-LIFE",
            outbox_id="EML-BOUNCE-WA-LIFE",
            bounce_id="BNC-BOUNCE-WA-LIFE",
        )
        first = TWS.process_batch(1, mode="safe_write")
        recovery_id = first["items"][0]["safe_write"]["recovery_task_id"]
        second = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(
            second["items"][0]["safe_write"]["action"],
            "bounce_whatsapp_ready",
        )
        self.conn.execute(
            "UPDATE customers SET status='暂停' WHERE id='CUS-TEST'"
        )
        self.conn.commit()

        old_status = AIP.provider_status
        AIP.provider_status = lambda: (_ for _ in ()).throw(
            AssertionError("provider must not be called for paused lifecycle")
        )
        try:
            out = TWS._generate_bounce_recovery_whatsapp_draft(
                self.conn, recovery_id
            )
        finally:
            AIP.provider_status = old_status

        self.assertEqual(out["blocked"], "lifecycle_paused")
        self.assertEqual(out["lifecycle"]["state"], "paused")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM whatsapp_outbox WHERE task_id=?",
                (recovery_id,),
            ).fetchone()[0],
            0,
        )

    def test_draft_mode_bounce_whatsapp_provider_failure_is_fail_closed(self):
        import agent_work_service as AWS
        import email_ai_provider as AIP

        self.add_task(
            "TSK-BOUNCE-WA-AIFAIL",
            "若无回复，准备一次简短 email 跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,whatsapp,email_status,is_primary,is_fallback,
                 is_do_not_send,verify_result,role_class
               ) VALUES(
                 'CON-BAD-WAF','CUS-TEST','Old Buyer','buyer@example.com',NULL,'bounce',0,0,
                 1,'退信','采购'
               ),
               (
                 'CON-WA-AIFAIL','CUS-TEST','WA Buyer',NULL,'+15559876543',NULL,0,1,
                 0,NULL,'采购'
               )"""
        )
        self.conn.execute(
            """INSERT INTO whatsapp_inbound(
                 id,phone_e164,message_key,direction,timestamp_text,message_type,
                 body,match_status,customer_id,contact_id,created_at,updated_at
               ) VALUES(
                 'WIN-WA-AIFAIL','+15559876543','msg-wa-aifail','inbound',
                 '2026-09-30 11:00:00','text','hello','imported',
                 'CUS-TEST','CON-WA-AIFAIL','2026-09-30 11:00:00','2026-09-30 11:00:00'
               )"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-BOUNCE-WA-AIFAIL", outbox_id="EML-BOUNCE-WA-AIFAIL"
        )
        self._seed_bounce(
            "TSK-BOUNCE-WA-AIFAIL",
            outbox_id="EML-BOUNCE-WA-AIFAIL",
            bounce_id="BNC-BOUNCE-WA-AIFAIL",
        )
        first = TWS.process_batch(1, mode="safe_write")
        recovery_id = first["items"][0]["safe_write"]["recovery_task_id"]
        TWS.process_batch(1, mode="safe_write")

        old_status = AIP.provider_status
        old_generate = AIP.generate_bounce_recovery_whatsapp
        old_timing = AWS._safe_send_time
        AIP.provider_status = lambda: {
            "configured": True,
            "mode": "codex",
            "model": "test-model",
            "effective_model": "test-model",
        }
        def fail_provider(context):
            raise AIP.EmailAIError("Codex provider timed out after 45s")
        AIP.generate_bounce_recovery_whatsapp = fail_provider
        AWS._safe_send_time = lambda customer, channel: {
            "send_at_beijing": "2099-01-01 10:30",
            "note": "test",
        }
        try:
            drafted = TWS.process_batch(1, mode="draft")
        finally:
            AIP.provider_status = old_status
            AIP.generate_bounce_recovery_whatsapp = old_generate
            AWS._safe_send_time = old_timing

        self.assertEqual(drafted["summary"]["drafts_prepared"], 0)
        result = drafted["items"][0]["draft_mode"]
        self.assertEqual(result["action"], "draft_blocked")
        self.assertEqual(result["failure_kind"], "provider_error")
        self.assertIn("timed out", result["block_reason"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM whatsapp_outbox WHERE task_id=?",
                (recovery_id,),
            ).fetchone()[0],
            0,
        )
        task = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id=?",
            (recovery_id,),
        ).fetchone()
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["processing_state"], "needs_human")
        notice = self.conn.execute(
            """SELECT kind,severity,is_resolved,body FROM crm_notifications
               WHERE dedupe_key=?""",
            (f"bounce-recovery-wa-ai:{recovery_id}",),
        ).fetchone()
        self.assertIsNotNone(notice)
        self.assertEqual(notice["kind"], "agent_ai_failure")
        self.assertEqual(notice["severity"], "error")
        self.assertEqual(notice["is_resolved"], 0)
        self.assertIn("未创建新的 WhatsApp 发送草稿", notice["body"])

    def test_draft_mode_bounce_email_provider_failure_is_fail_closed(self):
        import email_followup_service as EFS

        self.add_task(
            "TSK-BOUNCE-EMAIL-AIFAIL",
            "若无回复，准备一次简短 email 跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,email_status,is_primary,is_fallback,
                 is_do_not_send,email_mx,verify_result
               ) VALUES
               ('CON-BAD-EAF','CUS-TEST','Old Buyer','buyer@example.com','bounce',0,0,1,0,'退信'),
               ('CON-FB-EAF','CUS-TEST','Fallback Buyer','fallback@example.com',NULL,0,1,0,1,'通过')"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-BOUNCE-EMAIL-AIFAIL",
            outbox_id="EML-BOUNCE-EMAIL-AIFAIL",
        )
        self._seed_bounce(
            "TSK-BOUNCE-EMAIL-AIFAIL",
            outbox_id="EML-BOUNCE-EMAIL-AIFAIL",
            bounce_id="BNC-BOUNCE-EMAIL-AIFAIL",
            fallback_contact_id="CON-FB-EAF",
        )
        first = TWS.process_batch(1, mode="safe_write")
        recovery_id = first["items"][0]["safe_write"]["recovery_task_id"]

        old_generate = EFS.AIP.generate_followup
        def fail_provider(context):
            raise EFS.AIP.EmailAIError("Codex provider timed out after 45s")
        EFS.AIP.generate_followup = fail_provider
        try:
            drafted = TWS.process_batch(1, mode="draft")
        finally:
            EFS.AIP.generate_followup = old_generate

        self.assertEqual(drafted["summary"]["drafts_prepared"], 0)
        result = drafted["items"][0]["draft_mode"]
        self.assertEqual(result["action"], "draft_blocked")
        self.assertEqual(result["failure_kind"], "provider_error")
        self.assertIn("timed out", result["block_reason"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id=?",
                (recovery_id,),
            ).fetchone()[0],
            0,
        )
        task = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id=?",
            (recovery_id,),
        ).fetchone()
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["processing_state"], "needs_human")
        generation = self.conn.execute(
            """SELECT status,error,outbox_id
               FROM email_followup_generation WHERE task_id=?""",
            (recovery_id,),
        ).fetchone()
        self.assertIsNotNone(generation)
        self.assertEqual(generation["status"], "failed")
        self.assertIn("timed out", generation["error"])
        self.assertIsNone(generation["outbox_id"])

    def test_safe_write_bounce_step5_queries_one_official_phone_and_activates_registered_wa(self):
        self.add_task(
            "TSK-BOUNCE-WA-LOOKUP",
            "若无回复，准备一次简短 email 跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        now = "2026-09-30 10:00:00"
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,crm_customer_id,created_at,updated_at
               ) VALUES('PRO-WA-BNC','WA Bounce','wa bounce','CUS-TEST',?,?)""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,name,role_type,phone,source_type,source_url,
                 confidence,verification_status,is_primary,is_fallback,
                 wa_lookup_status,created_at,updated_at
               ) VALUES
               ('PCO-WA-BNC-1','PRO-WA-BNC','Buyer 1','procurement',
                '+15551230001','company_contact_page','https://example.com/contact',
                0.9,'accepted',1,1,'not_checked',?,?),
               ('PCO-WA-BNC-2','PRO-WA-BNC','Buyer 2','procurement',
                '+15551230002','company_contact_page','https://example.com/contact',
                0.8,'accepted',0,0,'not_checked',?,?)""",
            (now, now, now, now),
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,phone,whatsapp,email_status,is_primary,is_fallback,
                 is_do_not_send,verify_result,role_class,source,notes
               ) VALUES
               ('CON-BAD-WAL','CUS-TEST','Old Buyer','buyer@example.com',NULL,NULL,'bounce',0,0,
                1,'退信','采购','manual',NULL),
               ('CON-WAL-1','CUS-TEST','Buyer 1',NULL,'+15551230001',NULL,NULL,1,1,
                0,NULL,'采购','Prospect Discovery / company_contact_page',
                'Prospect PRO-WA-BNC / contact PCO-WA-BNC-1 / https://example.com/contact'),
               ('CON-WAL-2','CUS-TEST','Buyer 2',NULL,'+15551230002',NULL,NULL,0,0,
                0,NULL,'采购','Prospect Discovery / company_contact_page',
                'Prospect PRO-WA-BNC / contact PCO-WA-BNC-2 / https://example.com/contact')"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-BOUNCE-WA-LOOKUP", outbox_id="EML-BOUNCE-WA-LOOKUP"
        )
        self._seed_bounce(
            "TSK-BOUNCE-WA-LOOKUP",
            outbox_id="EML-BOUNCE-WA-LOOKUP",
            bounce_id="BNC-BOUNCE-WA-LOOKUP",
        )

        first = TWS.process_batch(1, mode="safe_write")
        recovery_id = first["items"][0]["safe_write"]["recovery_task_id"]

        original_lookup = TWS.PWL.WSC.create_phone_lookup
        calls = []
        def fake_lookup(phone):
            calls.append(phone)
            return {
                "ok": True,
                "id": "JOB-BNC-1",
                "phoneE164": "15551230001",
                "state": "completed",
                "status": "registered",
                "registered": True,
                "result": {
                    "source": "whatsapp_web",
                    "verification": "chat_identity",
                },
            }
        TWS.PWL.WSC.create_phone_lookup = fake_lookup
        try:
            second = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.PWL.WSC.create_phone_lookup = original_lookup

        result = second["items"][0]["safe_write"]
        self.assertEqual(calls, ["+15551230001"])
        self.assertEqual(result["action"], "bounce_whatsapp_ready")
        self.assertEqual(result["fallback_contact_id"], "CON-WAL-1")
        self.assertEqual(result["phone_lookup"]["status"], "registered")
        self.assertEqual(
            result["phone_lookup"]["prospect_contact_id"], "PCO-WA-BNC-1"
        )

        formal = self.conn.execute(
            "SELECT whatsapp FROM contacts WHERE id='CON-WAL-1'"
        ).fetchone()
        self.assertEqual(formal["whatsapp"], "+15551230001")
        untouched = self.conn.execute(
            """SELECT wa_lookup_status FROM prospect_contacts
               WHERE id='PCO-WA-BNC-2'"""
        ).fetchone()
        self.assertEqual(untouched["wa_lookup_status"], "not_checked")

        task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (recovery_id,)
        ).fetchone())
        self.assertEqual(task["auto_policy"], "prepare_whatsapp")
        self.assertEqual(task["requires_approval"], 1)
        self.assertEqual(task["processing_state"], "idle")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM whatsapp_outbox WHERE task_id=?",
                (recovery_id,),
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id=?",
                (recovery_id,),
            ).fetchone()[0],
            0,
        )

    def test_safe_write_bounce_step5_pending_lookup_gates_and_does_not_query_second_phone(self):
        self.add_task(
            "TSK-BOUNCE-WA-PENDING",
            "若无回复，准备一次简短 email 跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        now = "2026-09-30 10:00:00"
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,crm_customer_id,created_at,updated_at
               ) VALUES('PRO-WA-PEND-BNC','WA Pending','wa pending','CUS-TEST',?,?)""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,name,role_type,phone,source_type,source_url,
                 confidence,verification_status,is_primary,is_fallback,
                 wa_lookup_status,created_at,updated_at
               ) VALUES
               ('PCO-WAP-1','PRO-WA-PEND-BNC','Buyer 1','procurement',
                '+15551231111','company_homepage','https://example.com',
                0.9,'accepted',1,1,'not_checked',?,?),
               ('PCO-WAP-2','PRO-WA-PEND-BNC','Buyer 2','procurement',
                '+15551232222','company_homepage','https://example.com',
                0.8,'accepted',0,0,'not_checked',?,?)""",
            (now, now, now, now),
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,phone,email_status,is_primary,is_fallback,
                 is_do_not_send,verify_result,role_class,source,notes
               ) VALUES
               ('CON-BAD-WAP','CUS-TEST','Old Buyer','buyer@example.com',NULL,'bounce',0,0,
                1,'退信','采购','manual',NULL),
               ('CON-WAP-1','CUS-TEST','Buyer 1',NULL,'+15551231111',NULL,1,1,
                0,NULL,'采购','Prospect Discovery / company_homepage',
                'Prospect PRO-WA-PEND-BNC / contact PCO-WAP-1 / https://example.com'),
               ('CON-WAP-2','CUS-TEST','Buyer 2',NULL,'+15551232222',NULL,0,0,
                0,NULL,'采购','Prospect Discovery / company_homepage',
                'Prospect PRO-WA-PEND-BNC / contact PCO-WAP-2 / https://example.com')"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-BOUNCE-WA-PENDING", outbox_id="EML-BOUNCE-WA-PENDING"
        )
        self._seed_bounce(
            "TSK-BOUNCE-WA-PENDING",
            outbox_id="EML-BOUNCE-WA-PENDING",
            bounce_id="BNC-BOUNCE-WA-PENDING",
        )
        first = TWS.process_batch(1, mode="safe_write")
        recovery_id = first["items"][0]["safe_write"]["recovery_task_id"]

        original_lookup = TWS.PWL.WSC.create_phone_lookup
        calls = []
        def fake_lookup(phone):
            calls.append(phone)
            return {
                "ok": True,
                "id": "JOB-WAP-1",
                "phoneE164": "15551231111",
                "state": "pending",
                "status": "pending",
                "registered": None,
            }
        TWS.PWL.WSC.create_phone_lookup = fake_lookup
        try:
            second = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.PWL.WSC.create_phone_lookup = original_lookup

        result = second["items"][0]["safe_write"]
        self.assertEqual(calls, ["+15551231111"])
        self.assertEqual(result["action"], "gated_bounce_recovery")
        pending = self.conn.execute(
            """SELECT wa_lookup_status,wa_lookup_job_id FROM prospect_contacts
               WHERE id='PCO-WAP-1'"""
        ).fetchone()
        self.assertEqual(pending["wa_lookup_status"], "pending")
        self.assertEqual(pending["wa_lookup_job_id"], "JOB-WAP-1")
        untouched = self.conn.execute(
            """SELECT wa_lookup_status FROM prospect_contacts
               WHERE id='PCO-WAP-2'"""
        ).fetchone()
        self.assertEqual(untouched["wa_lookup_status"], "not_checked")
        task = self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id=?", (recovery_id,)
        ).fetchone()
        self.assertEqual(task["processing_state"], "needs_human")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM whatsapp_outbox WHERE task_id=?",
                (recovery_id,),
            ).fetchone()[0],
            0,
        )

    def test_final_bounce_gate_persists_six_layer_snapshot_and_does_not_repeat_research(self):
        self.add_task(
            "TSK-BOUNCE-GATE-FINAL",
            "若无回复，准备一次简短 email 跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,email_status,is_primary,is_fallback,
                 is_do_not_send,email_mx,verify_result
               ) VALUES(
                 'CON-BAD-GATE','CUS-TEST','Old Buyer','buyer@example.com','bounce',0,0,1,0,'退信'
               )"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-BOUNCE-GATE-FINAL", outbox_id="EML-BOUNCE-GATE-FINAL"
        )
        self._seed_bounce(
            "TSK-BOUNCE-GATE-FINAL",
            outbox_id="EML-BOUNCE-GATE-FINAL",
            bounce_id="BNC-BOUNCE-GATE-FINAL",
        )
        first = TWS.process_batch(1, mode="safe_write")
        recovery_id = first["items"][0]["safe_write"]["recovery_task_id"]

        calls = []
        original = TWS.CRS.research_customer_contacts
        def empty_research(conn, customer_id):
            calls.append(customer_id)
            return {
                "ok": True,
                "status": "no_contact_found",
                "created_count": 0,
                "existing_count": 0,
                "conflict_count": 0,
                "created": [],
                "existing": [],
                "conflicts": [],
                "skipped": [],
            }
        TWS.CRS.research_customer_contacts = empty_research
        try:
            second = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.CRS.research_customer_contacts = original

        self.assertEqual(second["items"][0]["safe_write"]["action"], "bounce_recovery_auto_wait")
        self.assertEqual(calls, ["CUS-TEST"])
        task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (recovery_id,)
        ).fetchone())
        snapshot = TWS._bounce_gate_snapshot_from_note(task["note"])
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["version"], "bounce-gate-v1")
        self.assertEqual(snapshot["stage"], "final_exhausted")
        self.assertEqual(
            set(snapshot["layers"]),
            {
                "accepted_email",
                "official_general_email",
                "official_business_email",
                "accepted_whatsapp",
                "official_phone_wa_lookup",
                "official_site_research",
            },
        )
        self.assertEqual(
            snapshot["layers"]["official_site_research"]["status"],
            "no_contact_found",
        )
        self.assertEqual(
            snapshot["resume_when"],
            [
                "accepted_email_available",
                "accepted_whatsapp_available",
                "research_candidate_verified_and_sendable",
            ],
        )
        queue = TWS.queue_snapshot(conn=self.conn, now=self.now, limit=100)
        item = next(x for x in queue["items"] if x["id"] == recovery_id)
        self.assertEqual(item["queue"], "auto_future")
        self.assertEqual(
            item["bounce_gate_snapshot"]["evidence_fingerprint"],
            snapshot["evidence_fingerprint"],
        )
        overview = TWS.task_work_overview(
            conn=self.conn, now=self.now, limit=100
        )
        self.assertNotIn(
            recovery_id, {x["task_id"] for x in overview["human"]}
        )
        notice = self.conn.execute(
            """SELECT occurrence_count,is_resolved FROM crm_notifications
               WHERE dedupe_key=?""",
            (f"task-worker-bounce-recovery:{recovery_id}",),
        ).fetchone()
        self.assertTrue(notice is None or notice["is_resolved"] == 1)

        # Even if an operator accidentally re-opens processing without changing
        # any evidence, the final Gate must not crawl the website again or spam
        # another notification occurrence.
        self.conn.execute(
            """UPDATE tasks SET processing_state='idle',
                      due_date='2026-09-30 15:59',next_worker_at='2026-09-30 15:59'
                 WHERE id=?""",
            (recovery_id,),
        )
        self.conn.commit()
        repeated = []
        def forbidden_research(conn, customer_id):
            repeated.append(customer_id)
            raise AssertionError("unchanged final Gate must not repeat website research")
        TWS.CRS.research_customer_contacts = forbidden_research
        try:
            third = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.CRS.research_customer_contacts = original
        self.assertEqual(
            third["items"][0]["safe_write"]["action"],
            "bounce_recovery_auto_wait",
        )
        self.assertEqual(repeated, [])
        notice2 = self.conn.execute(
            """SELECT occurrence_count FROM crm_notifications
               WHERE dedupe_key=?""",
            (f"task-worker-bounce-recovery:{recovery_id}",),
        ).fetchone()
        self.assertTrue(notice2 is None or notice2["occurrence_count"] <= 1)
        task2 = self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id=?", (recovery_id,)
        ).fetchone()
        self.assertEqual(task2["processing_state"], "idle")

    def test_needs_human_bounce_gate_resumes_when_accepted_whatsapp_appears(self):
        self.add_task(
            "TSK-BOUNCE-GATE-WA",
            "退信恢复: 通过 email 核验备用联系人；原退信邮箱 buyer@example.com 禁止使用",
            kind="action",
            due="2026-09-30 12:00:00",
            is_send=0,
        )
        self.set_structured(
            "TSK-BOUNCE-GATE-WA",
            "bounce_recovery",
            {
                "on_bounce": "disable_bounced_contact",
                "on_no_contact": "research_contact",
                "channel": "email",
                "allow_channel_switch": False,
                "requires_approval": True,
            },
            auto_policy="research_contact",
            max_attempts=2,
            requires_approval=True,
        )
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,
                 bounce_addr,created_at
               ) VALUES(
                 'EVT-BNC-GATE-WA','CUS-TEST','email','in','退信',
                 '2026-09-30 10:05:00','buyer@example.com','2026-09-30 10:05:00'
               )"""
        )
        self.conn.execute(
            """UPDATE tasks SET processing_state='needs_human',
                 event_id='EVT-BNC-GATE-WA'
               WHERE id='TSK-BOUNCE-GATE-WA'"""
        )
        self.conn.execute(
            """INSERT INTO email_bounces(
                 id,imap_folder,imap_uidvalidity,imap_uid,recipient,bounced_at,
                 customer_id,event_id,match_status,created_at,updated_at
               ) VALUES(
                 'BNC-GATE-WA','INBOX','1','BNC-GATE-WA','buyer@example.com',
                 '2026-09-30 10:05:00','CUS-TEST','EVT-BNC-GATE-WA','contact_only',
                 '2026-09-30 10:05:00','2026-09-30 10:05:00'
               )"""
        )
        self.conn.commit()

        before = TWS.queue_snapshot(conn=self.conn, now=self.now, limit=100)
        item = next(x for x in before["items"] if x["id"] == "TSK-BOUNCE-GATE-WA")
        self.assertEqual(item["queue"], "needs_human")

        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,whatsapp,is_fallback,is_do_not_send,role_class
               ) VALUES(
                 'CON-GATE-WA','CUS-TEST','WA Buyer','+15551112222',1,0,'采购'
               )"""
        )
        self.conn.execute(
            """INSERT INTO whatsapp_inbound(
                 id,phone_e164,message_key,direction,timestamp_text,message_type,
                 body,match_status,customer_id,contact_id,created_at,updated_at
               ) VALUES(
                 'WIN-GATE-WA','+15551112222','msg-gate-wa','inbound',
                 '2026-09-30 15:00:00','text','hello','imported',
                 'CUS-TEST','CON-GATE-WA','2026-09-30 15:00:00','2026-09-30 15:00:00'
               )"""
        )
        self.conn.commit()

        after = TWS.queue_snapshot(conn=self.conn, now=self.now, limit=100)
        item = next(x for x in after["items"] if x["id"] == "TSK-BOUNCE-GATE-WA")
        self.assertEqual(item["queue"], "auto_due")

        activated = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(
            activated["items"][0]["safe_write"]["action"],
            "bounce_whatsapp_ready",
        )
        task = self.conn.execute(
            """SELECT processing_state,auto_policy,is_send
               FROM tasks WHERE id='TSK-BOUNCE-GATE-WA'"""
        ).fetchone()
        self.assertEqual(task["processing_state"], "idle")
        self.assertEqual(task["auto_policy"], "prepare_whatsapp")
        self.assertEqual(task["is_send"], 1)

    def test_needs_human_bounce_gate_resumes_when_research_candidate_is_manually_verified(self):
        self.add_task(
            "TSK-BOUNCE-GATE-EMAIL",
            "退信恢复: 核验研究候选；原退信邮箱 buyer@example.com 禁止使用",
            kind="action",
            due="2026-09-30 12:00:00",
            is_send=0,
        )
        self.set_structured(
            "TSK-BOUNCE-GATE-EMAIL",
            "bounce_recovery",
            {
                "on_bounce": "disable_bounced_contact",
                "on_no_contact": "research_contact",
                "channel": "email",
                "allow_channel_switch": False,
                "requires_approval": True,
            },
            auto_policy="research_contact",
            max_attempts=2,
            requires_approval=True,
        )
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,
                 bounce_addr,created_at
               ) VALUES(
                 'EVT-BNC-GATE-EMAIL','CUS-TEST','email','in','退信',
                 '2026-09-30 10:05:00','buyer@example.com','2026-09-30 10:05:00'
               )"""
        )
        self.conn.execute(
            """UPDATE tasks SET processing_state='needs_human',
                 event_id='EVT-BNC-GATE-EMAIL'
               WHERE id='TSK-BOUNCE-GATE-EMAIL'"""
        )
        self.conn.execute(
            """INSERT INTO email_bounces(
                 id,imap_folder,imap_uidvalidity,imap_uid,recipient,bounced_at,
                 customer_id,event_id,match_status,created_at,updated_at
               ) VALUES(
                 'BNC-GATE-EMAIL','INBOX','1','BNC-GATE-EMAIL','buyer@example.com',
                 '2026-09-30 10:05:00','CUS-TEST','EVT-BNC-GATE-EMAIL','contact_only',
                 '2026-09-30 10:05:00','2026-09-30 10:05:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,is_fallback,is_do_not_send,email_mx,
                 verify_result,verify_note,source,role_class
               ) VALUES(
                 'CON-GATE-EMAIL','CUS-TEST','New Buyer','newbuyer@example.com',
                 0,1,NULL,'待核验','Agent官网研究候选；自动核验通过前禁止外发',
                 'Agent官网研究:https://example.com/contact','采购'
               )"""
        )
        self.conn.commit()
        before = TWS.queue_snapshot(conn=self.conn, now=self.now, limit=100)
        item = next(x for x in before["items"] if x["id"] == "TSK-BOUNCE-GATE-EMAIL")
        self.assertEqual(item["queue"], "needs_human")

        self.conn.execute(
            """UPDATE contacts SET verify_result='通过',email_mx=1,
                 is_do_not_send=0,verified_at='2026-09-30 15:30:00'
               WHERE id='CON-GATE-EMAIL'"""
        )
        self.conn.commit()
        after = TWS.queue_snapshot(conn=self.conn, now=self.now, limit=100)
        item = next(x for x in after["items"] if x["id"] == "TSK-BOUNCE-GATE-EMAIL")
        self.assertEqual(item["queue"], "auto_due")

        activated = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(
            activated["items"][0]["safe_write"]["action"],
            "bounce_fallback_ready",
        )
        self.assertEqual(
            activated["items"][0]["safe_write"]["fallback_contact_id"],
            "CON-GATE-EMAIL",
        )

    def test_needs_human_bounce_recovery_returns_to_auto_queue_after_verified_fallback(self):
        self.add_task(
            "TSK-BOUNCE-RESUME",
            "退信恢复: 通过 email 核验备用联系人；原退信邮箱 buyer@example.com 禁止使用",
            kind="action",
            due="2026-09-30 12:00:00",
            is_send=0,
        )
        self.conn.execute(
            "UPDATE tasks SET processing_state='needs_human' WHERE id='TSK-BOUNCE-RESUME'"
        )
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,
                 bounce_addr,created_at
               ) VALUES(
                 'EVT-BNC-RESUME','CUS-TEST','email','in','退信',
                 '2026-09-30 10:05:00','buyer@example.com','2026-09-30 10:05:00'
               )"""
        )
        self.conn.execute(
            "UPDATE tasks SET event_id='EVT-BNC-RESUME' WHERE id='TSK-BOUNCE-RESUME'"
        )
        self.conn.execute(
            """INSERT INTO email_bounces(
                 id,imap_folder,imap_uidvalidity,imap_uid,recipient,bounced_at,
                 customer_id,event_id,match_status,created_at,updated_at
               ) VALUES(
                 'BNC-RESUME','INBOX','1','BNC-RESUME','buyer@example.com',
                 '2026-09-30 10:05:00','CUS-TEST','EVT-BNC-RESUME','contact_only',
                 '2026-09-30 10:05:00','2026-09-30 10:05:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,is_fallback,is_do_not_send,email_mx,verify_result
               ) VALUES(
                 'CON-RESUME','CUS-TEST','Fallback','fallback@example.com',1,0,1,'通过'
               )"""
        )
        self.conn.commit()
        snap = TWS.queue_snapshot(conn=self.conn, now=self.now, limit=100)
        item = next(x for x in snap["items"] if x["id"] == "TSK-BOUNCE-RESUME")
        self.assertEqual(item["queue"], "auto_due")
        activated = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(activated["summary"]["safe_writes_executed"], 1)
        self.assertEqual(
            activated["items"][0]["planned_action"]["action"],
            "would_activate_bounce_fallback",
        )
        self.assertEqual(
            activated["items"][0]["safe_write"]["action"],
            "bounce_fallback_ready",
        )
        task = self.conn.execute(
            "SELECT kind,is_send,status,processing_state FROM tasks WHERE id='TSK-BOUNCE-RESUME'"
        ).fetchone()
        self.assertEqual(task["kind"], "follow_up")
        self.assertEqual(task["is_send"], 1)
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["processing_state"], "idle")

    def test_partial_cc_bounce_does_not_route_primary_no_reply_task(self):
        self.add_task(
            "TSK-BOUNCE-CC",
            "若无回复，准备一次简短 email 跟进",
            kind="follow_up",
            due="2026-09-30 12:00:00",
            is_send=1,
        )
        self._seed_sent_email("TSK-BOUNCE-CC", outbox_id="EML-BOUNCE-CC")
        self.conn.execute(
            "UPDATE email_outbox SET cc='cc@example.com' WHERE id='EML-BOUNCE-CC'"
        )
        self.conn.commit()
        self._seed_bounce(
            "TSK-BOUNCE-CC",
            outbox_id="EML-BOUNCE-CC",
            bounce_id="BNC-BOUNCE-CC",
            recipient="cc@example.com",
            delivery_status="partial_bounce",
        )
        context = TWS.load_task_context(self.conn, "TSK-BOUNCE-CC")
        classification = TWS.classify_task(context["task"])
        facts = TWS.evaluate_task_facts(context, classification)
        plan = TWS.plan_task_action(context, classification, facts)
        self.assertFalse(facts["bounce_exists"])
        self.assertEqual(facts["primary_branch"], "no_reply")
        self.assertEqual(plan["action"], "would_prepare_followup_draft")

    def test_internal_review_no_change_pauses_customer_and_closes_task(self):
        self.add_task(
            "TSK-IR-PAUSE",
            "内部复核是否有人工回复/退信；仍无回复则暂停并安静收尾",
            kind="waiting",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 09:00:00',
                                updated_at='2026-09-30 09:00:00'
               WHERE id='TSK-IR-PAUSE'"""
        )
        self.conn.commit()

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 1)
        self.assertEqual(
            out["items"][0]["safe_write"]["action"],
            "paused_customer_and_closed_task",
        )
        task = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id='TSK-IR-PAUSE'"
        ).fetchone()
        customer = self.conn.execute(
            "SELECT status FROM customers WHERE id='CUS-TEST'"
        ).fetchone()
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["processing_state"], "done")
        self.assertEqual(customer["status"], "暂停")

    def test_internal_review_status_toggle_does_not_block_email_evidence_and_contact_route(self):
        self.add_task(
            "TSK-IR-MAIL",
            "核实AGC Chemicals具体法人及塑料添加剂采购部门；核对旧表9.22邮件年份和收发证据",
            kind="action",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 09:00:00',
                                updated_at='2026-09-30 09:00:00'
               WHERE id='TSK-IR-MAIL'"""
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,is_primary,is_fallback,is_do_not_send,source
               ) VALUES(
                 'CON-IR-MAIL','CUS-TEST','Buyer','buyer@agc.com',1,0,0,'manual'
               )"""
        )
        self.conn.execute(
            """INSERT INTO change_log(
                 entity,entity_id,field,old_value,new_value,actor,reason,changed_at
               ) VALUES(
                 'tasks','TSK-IR-MAIL','status','open','done','web',
                 '待办维护','2026-09-30 10:00:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO change_log(
                 entity,entity_id,field,old_value,new_value,actor,reason,changed_at
               ) VALUES(
                 'tasks','TSK-IR-MAIL','status','done','open','web',
                 '待办维护','2026-09-30 10:01:00'
               )"""
        )
        self.conn.commit()

        calls = []
        original = TWS.EMC.history_search

        def fake_history_search(*, folder="INBOX", criterion="ALL", limit=50):
            calls.append((folder, criterion, limit))
            if folder == "Sent":
                return {
                    "ok": True,
                    "status": "history_search",
                    "items": [{
                        "uid": "901",
                        "folder": "Sent",
                        "date": "2024-09-22",
                        "subject": "Polymer additives",
                        "to": ["buyer@agc.com"],
                        "from": ["alexli@luokechem.com"],
                        "message_id": "<agc-sent@luokechem.com>",
                    }],
                }
            return {
                "ok": True,
                "status": "history_search",
                "items": [{
                    "uid": "902",
                    "folder": "INBOX",
                    "date": "2024-09-23",
                    "subject": "Re: Polymer additives",
                    "to": ["alexli@luokechem.com"],
                    "from": ["buyer@agc.com"],
                    "message_id": "<agc-reply@agc.com>",
                }],
            }

        TWS.EMC.history_search = fake_history_search
        try:
            context = TWS.load_task_context(self.conn, "TSK-IR-MAIL")
            classification = TWS.classify_task(context["task"])
            facts = TWS.evaluate_task_facts(context, classification)
            self.assertFalse(facts["new_user_input_exists"])

            out = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.EMC.history_search = original

        self.assertTrue(calls)
        self.assertEqual(out["summary"]["safe_writes_executed"], 1)
        item = out["items"][0]
        self.assertEqual(item["inferred_task_type"], "internal_review")
        self.assertEqual(
            item["planned_action"]["action"],
            "would_internal_review",
        )
        self.assertEqual(
            item["safe_write"]["action"],
            "routed_internal_review_to_contact_research",
        )
        self.assertFalse(item["safe_write"]["created_outbox"])
        evidence = item["safe_write"]["email_evidence"]
        self.assertEqual(evidence["target_years"], ["2024"])
        self.assertEqual(evidence["sent_count"], 1)
        self.assertEqual(evidence["inbound_count"], 1)

        task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-IR-MAIL'"
        ).fetchone())
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["processing_state"], "idle")
        self.assertIn("邮件历史证据已由 Agent 自动核验", task["action"])
        self.assertIn("Email MCP 只读历史检索完成", task["note"])
        self.assertIn("年份=2024", task["note"])
        self.assertEqual(
            TWS.classify_task(task)["inferred_task_type"],
            "contact_research",
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            0,
        )

    def test_internal_review_email_only_completes_without_outbound(self):
        self.add_task(
            "TSK-IR-MAIL-ONLY",
            "核对旧表9.22邮件年份和收发证据",
            kind="action",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 09:00:00',
                                updated_at='2026-09-30 09:00:00'
               WHERE id='TSK-IR-MAIL-ONLY'"""
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,is_primary,is_fallback,is_do_not_send,source
               ) VALUES(
                 'CON-IR-MAIL-ONLY','CUS-TEST','Buyer','buyer@example.com',1,0,0,'manual'
               )"""
        )
        self.conn.commit()

        original = TWS.EMC.history_search
        TWS.EMC.history_search = lambda **kwargs: {
            "ok": True,
            "status": "history_search",
            "items": (
                [{
                    "uid": "903",
                    "folder": "Sent",
                    "date": "2025-09-22",
                    "subject": "Old outreach",
                    "to": ["buyer@example.com"],
                    "from": ["alexli@luokechem.com"],
                    "message_id": "<old-sent@luokechem.com>",
                }]
                if kwargs.get("folder") == "Sent"
                else []
            ),
        }
        try:
            out = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.EMC.history_search = original

        item = out["items"][0]
        self.assertEqual(item["safe_write"]["action"], "completed_internal_review")
        self.assertEqual(item["safe_write"]["email_evidence"]["target_years"], ["2025"])
        row = self.conn.execute(
            "SELECT status,note FROM tasks WHERE id='TSK-IR-MAIL-ONLY'"
        ).fetchone()
        self.assertEqual(row["status"], "done")
        self.assertIn("年份=2025", row["note"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            0,
        )

    def test_internal_review_no_change_moves_to_low_frequency(self):
        self.add_task(
            "TSK-IR-LOW",
            "内部复核是否出现新项目；无新价值则转低频观察",
            kind="waiting",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 09:00:00',
                                updated_at='2026-09-30 09:00:00'
               WHERE id='TSK-IR-LOW'"""
        )
        self.conn.commit()

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 1)
        self.assertEqual(
            out["items"][0]["safe_write"]["action"],
            "moved_to_low_frequency",
        )
        source = self.conn.execute(
            "SELECT status FROM tasks WHERE id='TSK-IR-LOW'"
        ).fetchone()
        future = self.conn.execute(
            """SELECT * FROM tasks
               WHERE customer_id='CUS-TEST' AND status='open'
                 AND note LIKE '%来源待办：TSK-IR-LOW%'"""
        ).fetchone()
        self.assertEqual(source["status"], "done")
        self.assertIsNotNone(future)
        self.assertEqual(future["kind"], "waiting")
        self.assertEqual(future["is_send"], 0)
        self.assertTrue(future["due_date"].startswith("2026-10-30"))

    def test_internal_review_new_active_opportunity_materializes_execution_task(self):
        self.add_task(
            "TSK-IR-OPP",
            "内部复核是否出现新项目；无新价值则暂停并安静收尾",
            kind="waiting",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 09:00:00',
                                updated_at='2026-09-30 09:00:00'
               WHERE id='TSK-IR-OPP'"""
        )
        self.conn.execute(
            """INSERT INTO sales_opportunities(
                 id,customer_id,title,stage,priority,product_codes_json,
                 created_at,updated_at
               ) VALUES(
                 'OPP-IR','CUS-TEST','New AO requirement','engaged','normal','["AO-1010"]',
                 '2026-09-30 10:00:00','2026-09-30 10:00:00'
               )"""
        )
        self.conn.commit()

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 1)
        item = out["items"][0]
        self.assertTrue(item["facts"]["new_opportunity_exists"])
        self.assertEqual(
            item["planned_action"]["action"],
            "would_re_score_internal_review_opportunity",
        )
        self.assertEqual(
            item["safe_write"]["action"],
            "materialized_opportunity_stage_task",
        )
        row = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id='TSK-IR-OPP'"
        ).fetchone()
        self.assertEqual(row["status"], "done")
        created = self.conn.execute(
            """SELECT * FROM tasks WHERE opportunity_id='OPP-IR' AND status='open'
               ORDER BY created_at DESC,id DESC LIMIT 1"""
        ).fetchone()
        self.assertIsNotNone(created)
        self.assertEqual(created["task_type"], "opportunity_research_company")
        self.assertIn("【V3 Opportunity Task v1】", created["note"])
        self.assertEqual(created["processing_state"], "idle")
        customer = self.conn.execute(
            "SELECT status FROM customers WHERE id='CUS-TEST'"
        ).fetchone()
        self.assertEqual(customer["status"], "已发邮件")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            0,
        )

    def test_internal_review_pause_is_blocked_by_new_human_change(self):
        self.add_task(
            "TSK-IR-HUMAN",
            "内部复核是否出现新项目；无新价值则暂停并安静收尾",
            kind="waiting",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 09:00:00',
                                updated_at='2026-09-30 09:00:00'
               WHERE id='TSK-IR-HUMAN'"""
        )
        self.conn.execute(
            """INSERT INTO change_log(
                 entity,entity_id,field,old_value,new_value,actor,reason,changed_at
               ) VALUES(
                 'customers','CUS-TEST','profile_md','old','new','web',
                 '用户更新客户资料','2026-09-30 10:00:00'
               )"""
        )
        self.conn.commit()

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 1)
        item = out["items"][0]
        self.assertTrue(item["facts"]["new_user_input_exists"])
        self.assertEqual(
            item["planned_action"]["action"],
            "would_gate_internal_review_change",
        )
        self.assertEqual(
            item["safe_write"]["action"],
            "gated_internal_review_change",
        )
        row = self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id='TSK-IR-HUMAN'"
        ).fetchone()
        self.assertEqual(row["processing_state"], "needs_human")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            0,
        )

    def test_internal_review_pause_is_blocked_by_unverified_research_contact(self):
        self.add_task(
            "TSK-IR-CONTACT",
            "内部复核是否出现新项目；无新价值则暂停并安静收尾",
            kind="waiting",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 09:00:00',
                                updated_at='2026-09-30 09:00:00'
               WHERE id='TSK-IR-CONTACT'"""
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,is_primary,is_fallback,is_do_not_send,
                 source,verify_result
               ) VALUES
               ('CON-IR-OLD','CUS-TEST','Known','known@example.com',1,0,0,
                'manual','通过'),
               ('CON-IR-NEW','CUS-TEST','Candidate','candidate@example.com',0,0,1,
                'Agent官网研究:https://example.com/contact','待核验')"""
        )
        self.conn.commit()

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 1)
        item = out["items"][0]
        facts = item["facts"]
        self.assertTrue(facts["new_contact_exists"])
        self.assertTrue(facts["unresolved_research_contact_exists"])
        self.assertEqual(
            item["planned_action"]["action"],
            "would_refresh_internal_review_contact",
        )
        self.assertEqual(
            item["safe_write"]["action"],
            "gated_internal_review_change",
        )
        row = self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id='TSK-IR-CONTACT'"
        ).fetchone()
        self.assertEqual(row["processing_state"], "needs_human")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            0,
        )

    def test_internal_review_new_source_evidence_re_scores_and_routes_p1_07(self):
        self.add_task(
            "TSK-IR-SOURCE",
            "内部复核是否出现新项目；无新价值则暂停并安静收尾",
            kind="waiting",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 09:00:00',
                                updated_at='2026-09-30 09:00:00'
               WHERE id='TSK-IR-SOURCE'"""
        )
        self.conn.execute(
            """UPDATE customers
               SET profile_md='Polymer distributor with antioxidant applications'
               WHERE id='CUS-TEST'"""
        )
        self.conn.execute(
            """INSERT OR IGNORE INTO discovery_products(
                 product_code,category,created_at,updated_at
               ) VALUES(
                 'AO-1010','Antioxidant','2026-09-01 00:00:00','2026-09-01 00:00:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,country,
                 country_validation_status,buyer_fit,discovery_status,
                 crm_customer_id,created_at,updated_at
               ) VALUES(
                 'PRO-IR-SOURCE','Task Test Co','task test co','India',
                 'confirmed','target_buyer','promoted_to_crm',
                 'CUS-TEST','2026-09-01 00:00:00','2026-09-01 00:00:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO prospect_product_matches(
                 id,candidate_id,product_code,match_type,match_score,reason,
                 created_at,updated_at
               ) VALUES(
                 'PM-IR-SOURCE','PRO-IR-SOURCE','AO-1010','strong',40,
                 'exact AO-1010 evidence',
                 '2026-09-01 00:00:00','2026-09-01 00:00:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,is_primary,is_fallback,is_do_not_send,
                 email_mx,verify_result,verified_at,source
               ) VALUES(
                 'CON-IR-SOURCE','CUS-TEST','Procurement','buyer@example.com',
                 1,0,0,1,'通过','2026-09-01 00:00:00','manual'
               )"""
        )
        self.conn.execute(
            """INSERT INTO sales_opportunities(
                 id,customer_id,source_candidate_id,title,stage,priority,
                 product_codes_json,created_at,updated_at
               ) VALUES(
                 'OPP-IR-SOURCE','CUS-TEST','PRO-IR-SOURCE','AO-1010 opportunity',
                 'ready_to_contact','normal','["AO-1010"]',
                 '2026-09-01 00:00:00','2026-09-01 00:00:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,product_code,evidence_type,source_url,
                 raw_text,confidence,created_at
               ) VALUES(
                 'EVI-IR-SOURCE','PRO-IR-SOURCE','AO-1010','website_page',
                 'https://example.com/new-evidence',
                 'New antioxidant sourcing evidence',0.9,'2026-09-30 10:00:00'
               )"""
        )
        self.conn.commit()

        out = TWS.process_batch(1, mode="safe_write")
        self.assertEqual(out["summary"]["safe_writes_executed"], 1)
        item = out["items"][0]
        self.assertTrue(item["facts"]["new_source_evidence_exists"])
        self.assertEqual(
            item["planned_action"]["action"],
            "would_re_score_internal_review_opportunity",
        )
        result = item["safe_write"]
        self.assertEqual(result["action"], "routed_opportunity_to_p1_07")
        self.assertEqual(result["opportunity_id"], "OPP-IR-SOURCE")
        self.assertFalse(result["created_outbox"])
        score = self.conn.execute(
            "SELECT total_score,grade,score_version FROM prospect_scores WHERE candidate_id='PRO-IR-SOURCE'"
        ).fetchone()
        self.assertIsNotNone(score)
        self.assertGreater(score["total_score"], 0)
        self.assertEqual(score["score_version"], "v2.1")
        task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-IR-SOURCE'"
        ).fetchone())
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["processing_state"], "idle")
        self.assertEqual(task["kind"], "action")
        self.assertEqual(task["is_send"], 1)
        self.assertEqual(task["opportunity_id"], "OPP-IR-SOURCE")
        self.assertTrue(task["action"].startswith("首轮开发："))
        self.assertIn("agent_source=opportunity:OPP-IR-SOURCE", task["note"])
        self.assertEqual(
            TWS.classify_task(task)["inferred_task_type"],
            "first_touch",
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],
            0,
        )

    def test_internal_review_reply_still_routes_existing_reply_workflow(self):
        self.add_task(
            "TSK-IR-REPLY",
            "内部复核是否有人工回复/退信；无新价值则暂停",
            kind="waiting",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 09:00:00',
                                updated_at='2026-09-30 09:00:00'
               WHERE id='TSK-IR-REPLY'"""
        )
        self._seed_sent_email(
            "TSK-IR-REPLY", outbox_id="EML-IR-REPLY",
            sent_at="2026-09-30 09:30:00",
        )
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,
                 subject,body,created_at
               ) VALUES(
                 'EVT-IR-REPLY','CUS-TEST','Email','inbound','客户回复',
                 '2026-09-30 10:00:00','Re: Subject','Interested',
                 '2026-09-30 10:00:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO email_inbound(
                 id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,
                 from_addr,subject,body_text,received_at_bj,kind,match_status,
                 customer_id,outbox_id,task_id,event_id,created_at,updated_at
               ) VALUES(
                 'IN-IR-REPLY','INBOX','1','901','<ir-reply>','ir-reply',
                 'buyer@example.com','Re: Subject','Interested','2026-09-30 10:00:00',
                 'reply','applied','CUS-TEST','EML-IR-REPLY','TSK-IR-REPLY',
                 'EVT-IR-REPLY','2026-09-30 10:00:00','2026-09-30 10:00:00'
               )"""
        )
        self.conn.commit()

        out = TWS.process_batch(1, mode="safe_write")
        item = out["items"][0]
        self.assertEqual(item["facts"]["primary_branch"], "reply")
        self.assertEqual(
            item["planned_action"]["action"],
            "would_close_wait_and_route_reply",
        )
        self.assertEqual(
            item["safe_write"]["action"],
            "closed_wait_and_routed_reply",
        )
        source = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id='TSK-IR-REPLY'"
        ).fetchone()
        self.assertEqual(source["status"], "done")
        self.assertEqual(source["processing_state"], "done")
        review = self.conn.execute(
            """SELECT * FROM tasks
               WHERE customer_id='CUS-TEST' AND status='open'
                 AND event_id='EVT-IR-REPLY'"""
        ).fetchone()
        self.assertIsNotNone(review)
        self.assertEqual(
            TWS.classify_task(dict(review))["inferred_task_type"],
            "reply_review",
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            1,
        )

    def test_internal_review_bounce_precedes_new_change_routes(self):
        self.add_task(
            "TSK-IR-BOUNCE",
            "内部复核是否有人工回复/退信；无新价值则暂停",
            kind="waiting",
            due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-30 09:00:00',
                                updated_at='2026-09-30 09:00:00'
               WHERE id='TSK-IR-BOUNCE'"""
        )
        self._seed_sent_email(
            "TSK-IR-BOUNCE", outbox_id="EML-IR-BOUNCE",
            sent_at="2026-09-30 09:30:00",
        )
        self._seed_bounce(
            "TSK-IR-BOUNCE",
            outbox_id="EML-IR-BOUNCE",
            bounce_id="BNC-IR-BOUNCE",
            recipient="buyer@example.com",
        )
        context = TWS.load_task_context(self.conn, "TSK-IR-BOUNCE")
        classification = TWS.classify_task(context["task"])
        facts = TWS.evaluate_task_facts(context, classification)
        plan = TWS.plan_task_action(context, classification, facts)
        self.assertEqual(facts["primary_branch"], "bounce")
        self.assertEqual(plan["action"], "would_route_bounce_recovery")



    def test_strict_duplicate_detector_requires_same_action_and_same_trigger(self):
        action = "低频复核：仅检查是否有真实回复"
        self.add_task(
            "TSK-DUP-OLD", action,
            note="来源待办：TSK-SRC-1\n来源事件：EVT-SRC-1",
            kind="waiting",
        )
        self.add_task(
            "TSK-DUP-NEW", "  低频复核：仅检查是否有真实回复  ",
            note="来源待办: TSK-SRC-1\n来源事件: EVT-SRC-1",
            kind="waiting",
        )
        self.add_task(
            "TSK-DUP-DIFF", action,
            note="来源待办：TSK-SRC-2\n来源事件：EVT-SRC-2",
            kind="waiting",
        )
        self.add_task(
            "TSK-DUP-UNANCHORED", action,
            note="这是没有可靠来源锚点的旧任务",
            kind="waiting",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-01 09:00:00',
                                updated_at='2026-09-01 09:00:00'
               WHERE id='TSK-DUP-OLD'"""
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-02 09:00:00',
                                updated_at='2026-09-02 09:00:00'
               WHERE id='TSK-DUP-NEW'"""
        )
        self.conn.commit()

        snap = TWS.duplicate_task_snapshot(conn=self.conn, limit=100)
        self.assertEqual(snap["duplicate_group_count"], 1)
        self.assertEqual(snap["duplicate_task_count"], 1)
        group = snap["groups"][0]
        self.assertEqual(group["keep_task_id"], "TSK-DUP-NEW")
        self.assertEqual(group["duplicate_task_ids"], ["TSK-DUP-OLD"])
        self.assertIn("source_event:EVT-SRC-1", group["trigger_fingerprint"])
        self.assertIn("source_task:TSK-SRC-1", group["trigger_fingerprint"])
        ids = {x["id"] for x in group["tasks"]}
        self.assertNotIn("TSK-DUP-DIFF", ids)
        self.assertNotIn("TSK-DUP-UNANCHORED", ids)
        self.assertGreaterEqual(snap["unanchored_open"], 1)

    def test_duplicate_detector_uses_agent_source_as_reliable_trigger(self):
        self.add_task(
            "TSK-DUP-A1", "首轮开发：确认采购范围",
            note=(
                "agent_source=prospect:PRO-DUP:initial\n"
                "agent_channel=email"
            ),
        )
        self.add_task(
            "TSK-DUP-A2", "首轮开发：确认采购范围",
            note=(
                "agent_source=prospect:PRO-DUP:initial\n"
                "agent_channel=email"
            ),
        )
        snap = TWS.duplicate_task_snapshot(conn=self.conn, limit=100)
        self.assertEqual(snap["duplicate_group_count"], 1)
        self.assertIn(
            "agent_source:prospect:PRO-DUP:initial",
            snap["groups"][0]["trigger_fingerprint"],
        )


    def test_close_strict_duplicate_tasks_closes_old_only_and_logs(self):
        action = "低频复核：检查是否有真实回复"
        note = "来源待办：TSK-SRC-CLOSE\n来源事件：EVT-SRC-CLOSE"
        self.add_task("TSK-DUPC-OLD", action, note=note, kind="waiting")
        self.add_task("TSK-DUPC-NEW", action, note=note, kind="waiting")
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-01 09:00:00',
                                updated_at='2026-09-01 09:00:00'
               WHERE id='TSK-DUPC-OLD'"""
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-02 09:00:00',
                                updated_at='2026-09-02 09:00:00'
               WHERE id='TSK-DUPC-NEW'"""
        )
        self.conn.commit()

        result = TWS.close_strict_duplicate_tasks(
            self.conn, run_id="safe-dup-test"
        )
        self.conn.commit()
        self.assertEqual(result["detected_groups"], 1)
        self.assertEqual(result["closed_count"], 1)
        self.assertEqual(result["closed"][0]["task_id"], "TSK-DUPC-OLD")
        old = self.conn.execute(
            "SELECT status,processing_state,last_run_id FROM tasks WHERE id='TSK-DUPC-OLD'"
        ).fetchone()
        new = self.conn.execute(
            "SELECT status FROM tasks WHERE id='TSK-DUPC-NEW'"
        ).fetchone()
        self.assertEqual(old["status"], "done")
        self.assertEqual(old["processing_state"], "done")
        self.assertEqual(old["last_run_id"], "safe-dup-test")
        self.assertEqual(new["status"], "open")
        change = self.conn.execute(
            """SELECT old_value,new_value,reason,actor
               FROM change_log
               WHERE entity='tasks' AND entity_id='TSK-DUPC-OLD'
                 AND field='status'
               ORDER BY id DESC LIMIT 1"""
        ).fetchone()
        self.assertEqual(change["old_value"], "open")
        self.assertEqual(change["new_value"], "done")
        self.assertEqual(change["actor"], "task_worker")
        self.assertIn("TSK-DUPC-NEW", change["reason"])

    def test_close_strict_duplicate_tasks_skips_active_outbox(self):
        action = "若无回复，仅做一次简短邮件跟进"
        note = "来源待办：TSK-SRC-GATE\n来源事件：EVT-SRC-GATE"
        self.add_task("TSK-DUPG-OLD", action, note=note, kind="follow_up", is_send=1)
        self.add_task("TSK-DUPG-NEW", action, note=note, kind="follow_up", is_send=1)
        self.conn.execute(
            "UPDATE tasks SET created_at='2026-09-01 09:00:00' WHERE id='TSK-DUPG-OLD'"
        )
        self.conn.execute(
            "UPDATE tasks SET created_at='2026-09-02 09:00:00' WHERE id='TSK-DUPG-NEW'"
        )
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,task_id,to_addr,subject,body_text,status,
                 approval_status,content_hash,created_at,updated_at
               ) VALUES(
                 'EML-DUP-GATE','CUS-TEST','TSK-DUPG-OLD','buyer@example.com',
                 'Draft','Body','awaiting_approval','awaiting_approval',
                 'dup-gate-hash',?,?
               )""",
            (now, now),
        )
        self.conn.commit()

        result = TWS.close_strict_duplicate_tasks(
            self.conn, run_id="safe-dup-gate"
        )
        self.conn.commit()
        self.assertEqual(result["closed_count"], 0)
        self.assertEqual(result["skipped_count"], 1)
        self.assertEqual(result["skipped"][0]["reason"], "active_outbox_gate")
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM tasks WHERE id='TSK-DUPG-OLD'"
            ).fetchone()["status"],
            "open",
        )

    def test_safe_write_duplicate_cleanup_skips_live_lease_and_runs_before_queue(self):
        action = "内部复核：检查客户最新状态"
        note = "来源待办：TSK-SRC-LEASE\n来源事件：EVT-SRC-LEASE"
        self.add_task(
            "TSK-DUPL-OLD", action, note=note, kind="waiting",
            due="2026-10-05 10:00:00",
        )
        self.add_task(
            "TSK-DUPL-NEW", action, note=note, kind="waiting",
            due="2026-10-05 10:00:00",
        )
        self.conn.execute(
            """UPDATE tasks SET created_at='2026-09-01 09:00:00',
                                processing_state='claimed',
                                claimed_by='other-worker',
                                lease_until='2026-09-30 17:00:00'
               WHERE id='TSK-DUPL-OLD'"""
        )
        self.conn.execute(
            "UPDATE tasks SET created_at='2026-09-02 09:00:00' WHERE id='TSK-DUPL-NEW'"
        )
        self.conn.commit()

        blocked = TWS.process_batch(10, mode="safe_write")
        self.assertEqual(blocked["duplicate_cleanup"]["closed_count"], 0)
        self.assertEqual(blocked["duplicate_cleanup"]["skipped"][0]["reason"], "active_lease")
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM tasks WHERE id='TSK-DUPL-OLD'"
            ).fetchone()["status"],
            "open",
        )

        self.conn.execute(
            "UPDATE tasks SET lease_until='2026-09-30 15:00:00' WHERE id='TSK-DUPL-OLD'"
        )
        self.conn.commit()
        cleaned = TWS.process_batch(10, mode="safe_write")
        self.assertEqual(cleaned["summary"]["duplicate_tasks_closed"], 1)
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM tasks WHERE id='TSK-DUPL-OLD'"
            ).fetchone()["status"],
            "done",
        )
        # Both duplicates were future-due, so cleanup happened before normal queue selection.
        self.assertFalse(any(x["id"] == "TSK-DUPL-OLD" for x in cleaned["items"]))


    def test_fulfilled_detector_finds_four_strict_satisfied_task_types(self):
        # 1) waiting reply, then a real linked reply arrives.
        self.add_task(
            "TSK-FUL-REPLY", "等待客户回复后再判断",
            kind="waiting", due="2026-09-30 12:00:00",
        )
        self._seed_sent_email(
            "TSK-FUL-REPLY", outbox_id="EML-FUL-REPLY",
            sent_at="2026-09-30 09:00:00",
        )
        self.conn.execute(
            """INSERT INTO email_inbound(
                 id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,
                 from_addr,subject,body_text,received_at_bj,kind,match_status,
                 customer_id,outbox_id,task_id,created_at,updated_at
               ) VALUES(
                 'IN-FUL-REPLY','INBOX','1','501','<ful-reply>','ful-reply',
                 'buyer@example.com','Re: Subject','Interested','2026-09-30 10:00:00',
                 'reply','applied','CUS-TEST','EML-FUL-REPLY','TSK-FUL-REPLY',
                 '2026-09-30 10:00:00','2026-09-30 10:00:00'
               )"""
        )

        # 2) contact research has already found the requested verified procurement contact.
        self.add_task(
            "TSK-FUL-CONTACT", "继续寻找采购负责人",
            kind="action", due="2026-09-30 12:00:00",
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,role_class,email,is_primary,
                 is_do_not_send,verified_at,email_mx,verify_result
               ) VALUES(
                 'CON-FUL-PROC','CUS-TEST','Procurement Buyer','Procurement Manager',
                 '采购','procurement@example.com',1,0,
                 '2026-09-30 09:30:00',1,'通过'
               )"""
        )

        # 3) pure bounce-check task has a reliable permanent 5.x failure.
        self.add_task(
            "TSK-FUL-BOUNCE", "检查退信是否已确认 permanent",
            kind="action", due="2026-09-30 12:00:00",
        )
        self._seed_sent_email(
            "TSK-FUL-BOUNCE", outbox_id="EML-FUL-BOUNCE",
            sent_at="2026-09-30 09:00:00",
        )
        self._seed_bounce(
            "TSK-FUL-BOUNCE",
            outbox_id="EML-FUL-BOUNCE",
            bounce_id="BNC-FUL-BOUNCE",
            recipient="bounce@example.com",
        )
        self.conn.execute(
            """UPDATE email_bounces
               SET action='failed',status_code='5.1.1'
               WHERE id='BNC-FUL-BOUNCE'"""
        )
        self.conn.execute(
            """UPDATE tasks SET event_id='EVT-BNC-FUL-BOUNCE'
               WHERE id='TSK-FUL-BOUNCE'"""
        )

        # 4) explicit approval-wait task is already truly sent.
        self.add_task(
            "TSK-FUL-APPROVAL", "等待审批后发送确认",
            note="当前仅等待审批/发送结果。",
            kind="waiting", due="2026-09-30 12:00:00", is_send=1,
        )
        self._seed_sent_email(
            "TSK-FUL-APPROVAL", outbox_id="EML-FUL-APPROVAL",
            sent_at="2026-09-30 11:00:00",
        )
        self.conn.commit()

        snap = TWS.fulfilled_task_snapshot(conn=self.conn, limit=100)
        by_id = {x["task_id"]: x for x in snap["items"]}
        self.assertEqual(
            by_id["TSK-FUL-REPLY"]["reason"],
            "waiting_condition_satisfied_by_reply",
        )
        self.assertEqual(
            by_id["TSK-FUL-CONTACT"]["reason"],
            "contact_research_satisfied",
        )
        self.assertEqual(
            by_id["TSK-FUL-CONTACT"]["evidence"]["contact_id"],
            "CON-FUL-PROC",
        )
        self.assertEqual(
            by_id["TSK-FUL-BOUNCE"]["reason"],
            "bounce_check_satisfied_permanent",
        )
        self.assertEqual(
            by_id["TSK-FUL-BOUNCE"]["evidence"]["status_code"], "5.1.1"
        )
        self.assertEqual(
            by_id["TSK-FUL-APPROVAL"]["reason"],
            "approval_wait_satisfied_by_sent_outbox",
        )
        self.assertEqual(
            by_id["TSK-FUL-APPROVAL"]["evidence"]["outbox_id"],
            "EML-FUL-APPROVAL",
        )

        cleanup = TWS.close_fulfilled_tasks(
            self.conn, run_id="safe-fulfilled-four-types"
        )
        self.conn.commit()
        self.assertEqual(
            {x["task_id"] for x in cleanup["closed"]},
            {"TSK-FUL-CONTACT", "TSK-FUL-BOUNCE", "TSK-FUL-APPROVAL"},
        )
        skipped = {x["task_id"]: x["reason"] for x in cleanup["skipped"]}
        self.assertEqual(
            skipped["TSK-FUL-REPLY"], "owned_by_reply_transition"
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM tasks WHERE id='TSK-FUL-REPLY'"
            ).fetchone()["status"],
            "open",
        )

    def test_fulfilled_detector_is_conservative_on_pending_contact_temp_bounce_and_unsent_approval(self):
        self.add_task(
            "TSK-NOTFUL-CONTACT", "继续寻找采购负责人",
            kind="action",
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,role_class,email,is_primary,
                 is_do_not_send,verify_result
               ) VALUES(
                 'CON-NOTFUL','CUS-TEST','Possible Buyer','Procurement',
                 '采购','pending@example.com',1,1,'待核验'
               )"""
        )

        self.add_task(
            "TSK-NOTFUL-BOUNCE", "检查退信是否已确认 permanent",
            kind="action",
        )
        self._seed_sent_email(
            "TSK-NOTFUL-BOUNCE", outbox_id="EML-NOTFUL-BOUNCE",
        )
        self._seed_bounce(
            "TSK-NOTFUL-BOUNCE",
            outbox_id="EML-NOTFUL-BOUNCE",
            bounce_id="BNC-NOTFUL-BOUNCE",
        )
        self.conn.execute(
            """UPDATE email_bounces
               SET action='delayed',status_code='4.2.0'
               WHERE id='BNC-NOTFUL-BOUNCE'"""
        )
        self.conn.execute(
            """UPDATE tasks SET event_id='EVT-BNC-NOTFUL-BOUNCE'
               WHERE id='TSK-NOTFUL-BOUNCE'"""
        )

        self.add_task(
            "TSK-NOTFUL-APPROVAL", "等待审批后发送确认",
            note="仍处于待审批。",
            kind="waiting", is_send=1,
        )
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,task_id,to_addr,subject,body_text,status,
                 approval_status,content_hash,created_at,updated_at
               ) VALUES(
                 'EML-NOTFUL-APPROVAL','CUS-TEST','TSK-NOTFUL-APPROVAL',
                 'buyer@example.com','Draft','Body',
                 'awaiting_approval','awaiting_approval','notful-hash',?,?
               )""",
            (now, now),
        )
        self.conn.commit()

        snap = TWS.fulfilled_task_snapshot(conn=self.conn, limit=100)
        ids = {x["task_id"] for x in snap["items"]}
        self.assertNotIn("TSK-NOTFUL-CONTACT", ids)
        self.assertNotIn("TSK-NOTFUL-BOUNCE", ids)
        self.assertNotIn("TSK-NOTFUL-APPROVAL", ids)


    def test_safe_write_fulfilled_cleanup_closes_future_contact_task_before_queue(self):
        self.add_task(
            "TSK-FUL-CLOSE", "继续寻找采购负责人",
            kind="action", due="2026-10-05 12:00:00",
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,role_class,email,is_primary,
                 is_do_not_send,verified_at,email_mx,verify_result
               ) VALUES(
                 'CON-FUL-CLOSE','CUS-TEST','Buyer','Procurement Manager',
                 '采购','buyer-close@example.com',1,0,
                 '2026-09-30 09:30:00',1,'通过'
               )"""
        )
        self.conn.commit()
        email_before = self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox"
        ).fetchone()[0]

        out = TWS.process_batch(10, mode="safe_write")

        self.assertEqual(out["fulfilled_cleanup"]["detected_count"], 1)
        self.assertEqual(out["fulfilled_cleanup"]["closed_count"], 1)
        self.assertEqual(out["summary"]["fulfilled_tasks_closed"], 1)
        self.assertFalse(any(x["id"] == "TSK-FUL-CLOSE" for x in out["items"]))
        task = self.conn.execute(
            """SELECT status,processing_state,done_at,claimed_by,lease_until,last_run_id
               FROM tasks WHERE id='TSK-FUL-CLOSE'"""
        ).fetchone()
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["processing_state"], "done")
        self.assertIsNotNone(task["done_at"])
        self.assertIsNone(task["claimed_by"])
        self.assertIsNone(task["lease_until"])
        self.assertTrue(task["last_run_id"].startswith("safe-"))
        change = self.conn.execute(
            """SELECT reason,actor FROM change_log
               WHERE entity='tasks' AND entity_id='TSK-FUL-CLOSE'
                 AND field='status'
               ORDER BY changed_at DESC,id DESC LIMIT 1"""
        ).fetchone()
        self.assertEqual(change["actor"], "task_worker")
        self.assertIn("条件已满足自动收口", change["reason"])
        self.assertIn("已找到并核验联系人", change["reason"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            email_before,
        )

    def test_close_fulfilled_tasks_skips_active_outbox_gate_and_live_lease(self):
        self.add_task(
            "TSK-FUL-GATE", "等待客户回复后再判断",
            kind="waiting", due="2026-10-05 12:00:00",
        )
        self._seed_sent_email(
            "TSK-FUL-GATE", outbox_id="EML-FUL-GATE-SENT",
            sent_at="2026-09-30 09:00:00",
        )
        self.conn.execute(
            """INSERT INTO email_inbound(
                 id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,
                 from_addr,subject,body_text,received_at_bj,kind,match_status,
                 customer_id,outbox_id,task_id,created_at,updated_at
               ) VALUES(
                 'IN-FUL-GATE','INBOX','1','602','<ful-gate>','ful-gate',
                 'buyer@example.com','Re: Subject','Interested','2026-09-30 10:00:00',
                 'reply','applied','CUS-TEST','EML-FUL-GATE-SENT','TSK-FUL-GATE',
                 '2026-09-30 10:00:00','2026-09-30 10:00:00'
               )"""
        )
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,task_id,to_addr,subject,body_text,status,
                 approval_status,content_hash,created_at,updated_at
               ) VALUES(
                 'EML-FUL-GATE-ACTIVE','CUS-TEST','TSK-FUL-GATE',
                 'buyer@example.com','Draft','Body','awaiting_approval',
                 'awaiting_approval','ful-gate-active',?,?
               )""",
            (now, now),
        )

        self.add_task(
            "TSK-FUL-LEASE", "继续寻找采购负责人",
            kind="action", due="2026-10-05 12:00:00",
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,role_class,email,is_primary,
                 is_do_not_send,verified_at,email_mx,verify_result
               ) VALUES(
                 'CON-FUL-LEASE','CUS-TEST','Buyer','Procurement Manager',
                 '采购','buyer2@example.com',1,0,
                 '2026-09-30 09:30:00',1,'通过'
               )"""
        )
        self.conn.execute(
            """UPDATE tasks
               SET processing_state='claimed',claimed_by='other-worker',
                   claimed_at='2026-09-30 15:55:00',
                   lease_until='2026-09-30 17:00:00'
               WHERE id='TSK-FUL-LEASE'"""
        )
        self.conn.commit()

        result = TWS.close_fulfilled_tasks(
            self.conn, run_id="safe-fulfilled-gates"
        )
        self.conn.commit()

        self.assertEqual(result["closed_count"], 0)
        self.assertEqual(result["skipped_count"], 2)
        reasons = {
            x["task_id"]: x["reason"] for x in result["skipped"]
        }
        self.assertEqual(reasons["TSK-FUL-GATE"], "active_outbox_gate")
        self.assertEqual(reasons["TSK-FUL-LEASE"], "active_lease")
        rows = self.conn.execute(
            """SELECT id,status FROM tasks
               WHERE id IN ('TSK-FUL-GATE','TSK-FUL-LEASE')"""
        ).fetchall()
        self.assertEqual({r["status"] for r in rows}, {"open"})

    def test_close_fulfilled_tasks_revalidates_evidence_and_task_guard(self):
        self.add_task(
            "TSK-FUL-REVALIDATE", "继续寻找采购负责人",
            kind="action", due="2026-10-05 12:00:00",
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,role_class,email,is_primary,
                 is_do_not_send,verified_at,email_mx,verify_result
               ) VALUES(
                 'CON-FUL-REVALIDATE','CUS-TEST','Buyer','Procurement Manager',
                 '采购','buyer3@example.com',1,0,
                 '2026-09-30 09:30:00',1,'通过'
               )"""
        )
        self.conn.commit()

        stale = TWS.fulfilled_task_snapshot(conn=self.conn, limit=100)
        self.assertEqual(stale["fulfilled_count"], 1)
        self.conn.execute(
            """UPDATE contacts SET verify_result='待核验'
               WHERE id='CON-FUL-REVALIDATE'"""
        )
        self.conn.commit()
        original_snapshot = TWS.fulfilled_task_snapshot
        TWS.fulfilled_task_snapshot = lambda **kwargs: stale
        try:
            evidence_result = TWS.close_fulfilled_tasks(
                self.conn, run_id="safe-fulfilled-evidence"
            )
        finally:
            TWS.fulfilled_task_snapshot = original_snapshot
        self.assertEqual(evidence_result["closed_count"], 0)
        self.assertEqual(
            evidence_result["skipped"][0]["reason"],
            "fulfilled_evidence_changed",
        )

        self.conn.execute(
            """UPDATE contacts SET verify_result='通过'
               WHERE id='CON-FUL-REVALIDATE'"""
        )
        self.conn.commit()
        stale = TWS.fulfilled_task_snapshot(conn=self.conn, limit=100)
        self.conn.execute(
            """UPDATE tasks SET note='人工刚刚修改了该待办',
                                updated_at='2026-09-30 16:01:00'
               WHERE id='TSK-FUL-REVALIDATE'"""
        )
        self.conn.commit()
        TWS.fulfilled_task_snapshot = lambda **kwargs: stale
        try:
            task_result = TWS.close_fulfilled_tasks(
                self.conn, run_id="safe-fulfilled-task-change"
            )
        finally:
            TWS.fulfilled_task_snapshot = original_snapshot
        self.assertEqual(task_result["closed_count"], 0)
        self.assertEqual(task_result["skipped"][0]["reason"], "task_changed")
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM tasks WHERE id='TSK-FUL-REVALIDATE'"
            ).fetchone()["status"],
            "open",
        )


    def test_p1_ui_overview_groups_only_user_relevant_summary(self):
        self.add_task(
            "TSK-OV-AI",
            "等待 Provider 恢复后重新获取个性化首触达结果",
            note="provider_retryable=1",
            kind="waiting",
        )
        self.add_task(
            "TSK-OV-LINKEDIN",
            "LinkedIn联系采购负责人",
            kind="action",
        )
        self.add_task(
            "TSK-OV-AIFAIL",
            "Agent停在人工门禁：Provider 多轮失败",
            note="Provider 重试失败，需要人工查看",
            kind="action",
        )
        self.conn.execute(
            """UPDATE tasks SET processing_state='needs_human'
               WHERE id='TSK-OV-AIFAIL'"""
        )
        self.add_task(
            "TSK-OV-APPROVAL",
            "首轮开发：确认聚合物添加剂采购范围",
            kind="action",
            is_send=1,
        )
        now = "2026-09-30 15:50:00"
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,task_id,to_addr,subject,body_text,status,
                 approval_status,content_hash,created_at,updated_at
               ) VALUES(
                 'EML-OV-APPROVAL','CUS-TEST','TSK-OV-APPROVAL',
                 'buyer@example.com','Draft','Body','awaiting_approval',
                 'awaiting_approval','ov-approval-hash',?,?
               )""",
            (now, now),
        )
        self.add_task(
            "TSK-OV-DISPATCH",
            "等待派发结果；失败时人工核对发送状态",
            kind="waiting",
            is_send=1,
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,task_id,to_addr,subject,body_text,status,
                 approval_status,content_hash,approved_at,created_at,updated_at
               ) VALUES(
                 'EML-OV-DISPATCH','CUS-TEST','TSK-OV-DISPATCH',
                 'buyer@example.com','Approved','Body','failed',
                 'approved','ov-dispatch-hash',?,?,?
               )""",
            (now, now, now),
        )
        self.add_task(
            "TSK-OV-AUTO",
            "内部复核客户是否有人工回复/退信",
            kind="waiting",
        )
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-OV-PAUSED','Auto Paused Co','暂停',?,?)""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO change_log(
                 entity,entity_id,field,old_value,new_value,actor,reason,changed_at
               ) VALUES(
                 'tasks','TSK-OV-AUTO','due_date','2026-09-29','2026-10-30',
                 'task_worker','General Task Worker：自动顺延',?
               )""",
            (now,),
        )
        self.conn.execute(
            """INSERT INTO change_log(
                 entity,entity_id,field,old_value,new_value,actor,reason,changed_at
               ) VALUES(
                 'customers','CUS-OV-PAUSED','status','已发邮件','暂停',
                 'task_worker','General Task Worker：无变化后暂停',?
               )""",
            (now,),
        )
        self.conn.commit()

        out = TWS.task_work_overview(conn=self.conn, limit=8, now=self.now)

        self.assertEqual(out["counts"]["today_auto"], 1)
        self.assertEqual(out["counts"]["waiting_ai"], 2)
        self.assertEqual(out["counts"]["approval"], 1)
        self.assertEqual(out["counts"]["auto_paused"], 1)
        self.assertEqual(out["counts"]["human"], 2)
        self.assertTrue(out["full_backlog_hidden_by_default"])
        waiting_ids = {x["task_id"] for x in out["waiting_ai"]}
        self.assertEqual(waiting_ids, {"TSK-OV-AI", "TSK-OV-LINKEDIN"})
        human = {x["task_id"]: x["category"] for x in out["human"]}
        self.assertNotIn("TSK-OV-LINKEDIN", human)
        self.assertEqual(human["TSK-OV-AIFAIL"], "Agent 多轮失败")
        self.assertEqual(human["TSK-OV-DISPATCH"], "P1发送风险")
        self.assertEqual(out["approval"][0]["id"], "TSK-OV-APPROVAL")
        self.assertEqual(out["recent"][0]["customer_name"], "Auto Paused Co")
        self.assertTrue(all(
            x["category"] in {
                "商业决策", "P1发送风险", "技术证据不足", "身份冲突",
                "LinkedIn 人工动作", "电话人工动作", "Agent 多轮失败",
            }
            for x in out["human"]
        ))

    def test_human_work_checklist_distinguishes_manual_channel_from_sent_verification(self):
        self.add_task(
            "TSK-HUMAN-CHANNEL",
            "等待人工渠道选择：JPC 官网表单 / Guillermo LinkedIn",
            note=(
                "官方邮箱无 MX；当前可用渠道仅官网 contact form / LinkedIn，属于人工外部动作，不自动提交。\n"
                "【LinkedIn AI准备】\n"
                "LinkedIn：https://www.linkedin.com/in/guillermo-example\n"
                "AI文案来源=Provider/test-model；prompt=linkedin-outreach-v1-researched；confidence=0.90\n"
                "背调依据：官网业务与联系人资料\n"
                "履历核验：current；依据：当前公开资料确认仍任职目标公司\n"
                "连接邀请备注：Hi Guillermo, I would value connecting regarding supplier evaluation.\n"
                "通过后消息：Hi Guillermo, could you advise who evaluates additional suppliers?"
            ),
            kind="waiting",
        )
        self.add_task(
            "TSK-HUMAN-SENT",
            "等待客户回复",
            note=(
                "waiting/no-reply 缺少可靠实发证据；CRM 找不到与本待办对应的 Email/WhatsApp sent 证据，"
                "转人工核验。"
            ),
            kind="waiting",
        )
        self.conn.execute(
            "UPDATE tasks SET processing_state='needs_human' WHERE id IN ('TSK-HUMAN-CHANNEL','TSK-HUMAN-SENT')"
        )
        self.conn.commit()

        out = TWS.task_work_overview(conn=self.conn, limit=20, now=self.now)
        human = {x["task_id"]: x for x in out["human"]}

        channel = human["TSK-HUMAN-CHANNEL"]
        self.assertEqual(channel["work_type"], "choose_outreach_channel")
        self.assertEqual(channel["work_title"], "需要人工选择触达渠道")
        self.assertEqual(channel["channel_options"], ["官网表单", "LinkedIn"])
        self.assertEqual(channel["action_kind"], "open_customer")
        self.assertIn("记录结果", channel["work_instruction"])

        sent = human["TSK-HUMAN-SENT"]
        self.assertEqual(sent["work_type"], "verify_send_result")
        self.assertEqual(sent["work_title"], "需要核验发送结果")
        self.assertEqual(sent["action_kind"], "p1_verify")
        self.assertIn("避免重复发送", sent["stop_reason"])

    def test_linkedin_human_task_exposes_profile_website_and_suggested_message(self):
        self.conn.execute(
            "UPDATE customers SET domain=?,profile_md=? WHERE id='CUS-TEST'",
            ("example.com", "官网 https://example.com/ ; 联系人资料已核验"),
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,role_class,notes,is_primary,is_fallback,is_do_not_send)
               VALUES('CON-LI','CUS-TEST','Roberto Example','Operations','其他',?,0,0,0)""",
            ("LinkedIn https://www.linkedin.com/in/roberto-example",),
        )
        self.add_task(
            "TSK-LI-CONTEXT",
            "通过LinkedIn联系Roberto Example，确认原料采购负责人",
            note=(
                "LinkedIn人工发送节点。\n"
                "【LinkedIn AI准备】\n"
                "LinkedIn：https://www.linkedin.com/in/roberto-example\n"
                "AI文案来源=Provider/test-model；prompt=linkedin-outreach-v1-researched；confidence=0.90\n"
                "背调依据：官网业务；Roberto Operations职责\n"
                "履历核验：current；依据：当前公开资料确认仍任职 Example Polymer\n"
                "连接邀请备注：Hi Roberto, I work with polymer additives and would value connecting regarding the right sourcing contact.\n"
                "通过后消息：Hi Roberto, could you point me to the colleague handling additive sourcing? Thanks.\n"
                "安全边界：仅供人工 LinkedIn 执行；系统不会自动发送。"
            ),
            kind="waiting",
        )
        self.conn.execute(
            "UPDATE tasks SET processing_state='needs_human' WHERE id='TSK-LI-CONTEXT'"
        )
        self.conn.commit()

        out = TWS.task_work_overview(conn=self.conn, limit=20, now=self.now)
        item = next(x for x in out["human"] if x["task_id"] == "TSK-LI-CONTEXT")
        self.assertEqual(item["linkedin_url"], "https://www.linkedin.com/in/roberto-example")
        self.assertEqual(item["website_url"], "https://example.com")
        self.assertEqual(item["connection_note"], "Hi Roberto, I work with polymer additives and would value connecting regarding the right sourcing contact.")
        self.assertEqual(item["post_accept_message"], "Hi Roberto, could you point me to the colleague handling additive sourcing? Thanks.")
        self.assertEqual(
            item["suggested_message"],
            "Hi Roberto, could you point me to the colleague handling additive sourcing? Thanks.",
        )

    def test_linkedin_channel_choice_recovers_profile_url_from_customer_profile(self):
        self.conn.execute(
            "UPDATE customers SET domain=?,profile_md=? WHERE id='CUS-TEST'",
            (
                "example.com",
                "官网：https://example.com/\n来源：https://www.linkedin.com/in/guillermo-example",
            ),
        )
        self.add_task(
            "TSK-LI-CHOICE",
            "等待人工渠道选择：官网表单 / Guillermo LinkedIn",
            note=(
                "当前可用渠道仅官网表单或 LinkedIn，属于人工外部动作，不自动提交。\n"
                "【LinkedIn AI准备】\n"
                "LinkedIn：https://www.linkedin.com/in/guillermo-example\n"
                "官网：https://example.com\n"
                "AI文案来源=Provider/test-model；prompt=linkedin-outreach-v1-researched；confidence=0.90\n"
                "背调依据：官网业务与联系人资料\n"
                "履历核验：current；依据：当前公开资料确认仍任职目标公司\n"
                "连接邀请备注：Hi Guillermo, I work with polymer additives and would value connecting regarding supplier evaluation.\n"
                "通过后消息：Hi Guillermo, could you advise who evaluates additional suppliers?"
            ),
            kind="waiting",
        )
        self.conn.execute(
            "UPDATE tasks SET processing_state='needs_human' WHERE id='TSK-LI-CHOICE'"
        )
        self.conn.commit()

        out = TWS.task_work_overview(conn=self.conn, limit=20, now=self.now)
        item = next(x for x in out["human"] if x["task_id"] == "TSK-LI-CHOICE")
        self.assertEqual(item["linkedin_url"], "https://www.linkedin.com/in/guillermo-example")
        self.assertEqual(item["website_url"], "https://example.com")

    def test_needs_human_waiting_reply_with_linkedin_text_is_not_reclaimed(self):
        self.add_task(
            "TSK-HUMAN-LI-WAIT",
            "等待人工渠道选择：官网表单 / Guillermo LinkedIn",
            note=(
                "当前可用渠道仅官网表单或 LinkedIn，属于人工外部动作，不自动提交。\n"
                "LinkedIn：https://www.linkedin.com/in/guillermo-example\n"
                "【自动核验仍不确定】已查询 Email MCP / WhatsApp Scheduler，但发送状态仍无唯一可靠结论；"
                "仅此情况需要人工核验发送结果。"
            ),
            kind="waiting",
        )
        self.conn.execute(
            "UPDATE tasks SET processing_state='needs_human' WHERE id='TSK-HUMAN-LI-WAIT'"
        )
        self.conn.commit()

        task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-HUMAN-LI-WAIT'"
        ).fetchone())
        classification = TWS.classify_task(task)
        self.assertEqual(classification["inferred_task_type"], "waiting_reply")
        self.assertTrue(TWS._linkedin_action_requested(task))
        self.assertFalse(TWS.LOS.task_note_ready(task))

        snap = TWS.queue_snapshot(conn=self.conn, limit=100, now=self.now)
        item = next(x for x in snap["items"] if x["id"] == "TSK-HUMAN-LI-WAIT")
        self.assertEqual(item["queue"], "needs_human")
        self.assertEqual(item["processing_state"], "needs_human")

        out = TWS.process_batch(20, mode="safe_write")
        self.assertNotIn("TSK-HUMAN-LI-WAIT", {x["id"] for x in out["items"]})
        after = self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id='TSK-HUMAN-LI-WAIT'"
        ).fetchone()
        self.assertEqual(after["processing_state"], "needs_human")

    def test_needs_human_true_linkedin_manual_can_still_auto_prepare(self):
        self.add_task(
            "TSK-LI-HUMAN-PREP",
            "通过LinkedIn联系采购负责人",
            note="LinkedIn人工发送节点。渠道：https://www.linkedin.com/in/not-ready",
            kind="waiting",
        )
        self.conn.execute(
            "UPDATE tasks SET processing_state='needs_human' WHERE id='TSK-LI-HUMAN-PREP'"
        )
        self.conn.commit()
        task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-LI-HUMAN-PREP'"
        ).fetchone())
        classification = TWS.classify_task(task)
        self.assertEqual(classification["inferred_task_type"], "linkedin_manual")
        snap = TWS.queue_snapshot(conn=self.conn, limit=100, now=self.now)
        item = next(x for x in snap["items"] if x["id"] == "TSK-LI-HUMAN-PREP")
        self.assertEqual(item["queue"], "auto_due")

    def test_linkedin_manual_task_is_provider_prepared_before_human_queue(self):
        self.conn.execute(
            "UPDATE customers SET domain=?,profile_md=? WHERE id='CUS-TEST'",
            (
                "example.com",
                "官网确认 Example Polymer 为工程塑料配混企业；公开资料显示 Roberto Example 任 Operations。",
            ),
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,role_class,notes,is_primary,is_fallback,is_do_not_send)
               VALUES('CON-LI-PREP','CUS-TEST','Roberto Example','Operations','其他',?,0,0,0)""",
            ("LinkedIn: https://www.linkedin.com/in/roberto-example",),
        )
        self.add_task(
            "TSK-LI-PREP",
            "通过LinkedIn联系Roberto Example，确认添加剂采购/R&D负责人",
            note="LinkedIn人工发送节点。",
            kind="waiting",
        )
        old_status = TWS.LOS.AIP.provider_status
        old_generate = TWS.LOS.AIP.generate_linkedin_outreach
        TWS.LOS.AIP.provider_status = lambda: {
            "configured": True, "effective_model": "test-model", "mode": "fake",
        }
        TWS.LOS.AIP.generate_linkedin_outreach = lambda context: {
            "summary": "基于客户背调和联系人职责生成。",
            "contact_employment_status": "current",
            "contact_employment_basis": ["公开资料确认 Roberto Example 当前仍任职 Example Polymer"],
            "personalization_basis": [
                "Example Polymer 为工程塑料配混企业",
                "Roberto Example 当前为 Operations，采购职责未确认",
            ],
            "connection_note": "Hi Roberto, I work with polymer additives and would value connecting regarding the right sourcing contact.",
            "suggested_message": (
                "Hi Roberto, I’m Alex from Qingdao Luoke Chemical in China. "
                "Could you please advise who handles polymer-additive sourcing or technical evaluation for your compounds? Thanks."
            ),
            "confidence": 0.91,
            "risk_flags": [],
        }
        try:
            out = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.LOS.AIP.provider_status = old_status
            TWS.LOS.AIP.generate_linkedin_outreach = old_generate

        result = out["items"][0]["safe_write"]
        self.assertTrue(result["executed"])
        self.assertEqual(result["action"], "linkedin_prep_ready")
        task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-LI-PREP'"
        ).fetchone())
        self.assertEqual(task["processing_state"], "needs_human")
        self.assertIn("【LinkedIn AI准备】", task["note"])
        self.assertIn("AI文案来源=Provider/test-model", task["note"])
        self.assertIn("背调依据：", task["note"])
        self.assertIn("履历核验：current", task["note"])
        self.assertIn("连接邀请备注：Hi Roberto", task["note"])
        self.assertIn("通过后消息：Hi Roberto", task["note"])
        self.assertIn("Connect / 加为好友", task["note"])
        self.assertIn("https://www.linkedin.com/in/roberto-example", task["note"])
        self.assertIn("通过后消息：Hi Roberto", task["note"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)

    def test_contact_research_with_historical_linkedin_text_is_not_manual_linkedin(self):
        task = {
            "action": (
                "寻找VAMP TECH现任原料采购/Procurement/Purchasing或R&D联系人；"
                "原LinkedIn目标Roberto已退休，仅保留转介备用"
            ),
            "note": "原LinkedIn：https://www.linkedin.com/in/roberto-example",
        }
        self.assertFalse(TWS._linkedin_action_requested(task))
        classification = TWS.classify_task({
            **task,
            "kind": "action",
            "is_send": 0,
            "task_type": None,
            "rule_version": None,
        })
        self.assertEqual(classification["inferred_task_type"], "contact_research")

    def test_linkedin_retired_target_is_rerouted_to_current_contact_research(self):
        self.conn.execute(
            "UPDATE customers SET domain=?,profile_md=? WHERE id='CUS-TEST'",
            ("example.com", "官网确认 Example Polymer 为工程塑料配混企业。"),
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,role_class,notes,is_primary,is_fallback,is_do_not_send)
               VALUES('CON-LI-RET','CUS-TEST','Roberto Retired','Historical Procurement','采购',?,0,0,0)""",
            (
                "LinkedIn: https://www.linkedin.com/in/roberto-retired\n"
                "履历证据：Procurement Manager 任职已结束；当前为 Pensionato / 退休。",
            ),
        )
        self.add_task(
            "TSK-LI-RET",
            "通过LinkedIn联系Roberto Retired，确认添加剂采购/R&D负责人",
            note="LinkedIn人工发送节点。LinkedIn：https://www.linkedin.com/in/roberto-retired",
            kind="waiting",
        )
        old_status = TWS.LOS.AIP.provider_status
        old_generate = TWS.LOS.AIP.generate_linkedin_outreach
        TWS.LOS.AIP.provider_status = lambda: {
            "configured": True, "effective_model": "test-model", "mode": "fake",
        }
        TWS.LOS.AIP.generate_linkedin_outreach = lambda context: {
            "summary": "联系人已退休，不应作为当前采购目标。",
            "contact_employment_status": "retired",
            "contact_employment_basis": [
                "公开履历显示 Procurement Manager 任职已结束",
                "当前状态为 Pensionato / 退休",
            ],
            "personalization_basis": ["历史 Procurement Manager"],
            "suggested_message": "Hi Roberto, could you point me to your former colleague handling procurement?",
            "confidence": 0.95,
            "risk_flags": [],
        }
        try:
            out = TWS.process_batch(1, mode="safe_write")
        finally:
            TWS.LOS.AIP.provider_status = old_status
            TWS.LOS.AIP.generate_linkedin_outreach = old_generate
        result = out["items"][0]["safe_write"]
        self.assertTrue(result["executed"])
        self.assertEqual(result["action"], "linkedin_noncurrent_target_rerouted")
        self.assertEqual(result["employment_status"], "retired")
        self.assertTrue(result["referral_fallback"])
        source = self.conn.execute(
            "SELECT status,processing_state,note FROM tasks WHERE id='TSK-LI-RET'"
        ).fetchone()
        self.assertEqual(source["status"], "done")
        self.assertEqual(source["processing_state"], "done")
        child = self.conn.execute(
            """SELECT id,status,action,kind,processing_state,note FROM tasks
               WHERE customer_id='CUS-TEST' AND status='open' AND id<>'TSK-LI-RET'
                 AND action LIKE '寻找%现任原料采购%'
               ORDER BY id DESC LIMIT 1"""
        ).fetchone()
        self.assertIsNotNone(child)
        self.assertEqual(child["kind"], "action")
        self.assertEqual(child["processing_state"], "idle")
        self.assertIn("仅保留转介备用", child["action"])
        self.assertIn("履历状态：retired", child["note"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)

    def test_source_refs_parse_system_generated_chinese_markers(self):
        refs = TWS._source_refs({
            "note": (
                "【系统自动生成】\n"
                "来源待办：TSK-0123\n"
                "来源事件: EVT-0456\n"
                "后续仅内部复核"
            )
        })
        self.assertEqual(refs["source_task_id"], "TSK-0123")
        self.assertEqual(refs["source_event_id"], "EVT-0456")

    def test_worker_views_expose_linked_opportunity_context_but_keep_legacy_tasks_unlinked(self):
        self.conn.execute(
            "INSERT OR IGNORE INTO products(code,name,category,source) VALUES('AO-1010','Antioxidant 1010','ANTIOXIDANTS','test')"
        )
        opp = OPS.create_opportunity(
            self.conn, "CUS-TEST", title="Worker AO project", stage="engaged",
            product_codes=["AO-1010"], application="PP masterbatch",
        )
        self.add_task(
            "TSK-OPP-WORKER", "等待 AI Provider 返回项目草稿",
            note="provider retry", kind="waiting", due="2026-09-30 15:00:00",
        )
        self.add_task(
            "TSK-LEGACY-WORKER", "等待 AI Provider 返回旧任务草稿",
            note="provider retry", kind="waiting", due="2026-09-30 15:30:00",
        )
        self.conn.execute(
            "UPDATE tasks SET opportunity_id=? WHERE id='TSK-OPP-WORKER'", (opp["id"],)
        )
        self.conn.commit()

        queue = TWS.queue_snapshot(conn=self.conn, limit=100, now=self.now)
        q = {x["id"]: x for x in queue["items"]}
        self.assertEqual(q["TSK-OPP-WORKER"]["opportunity_context"]["opportunity_id"], opp["id"])
        self.assertEqual(q["TSK-OPP-WORKER"]["opportunity_context"]["stage_label"], "已互动")
        self.assertEqual(q["TSK-OPP-WORKER"]["opportunity_context"]["product_codes"], ["AO-1010"])
        self.assertIsNone(q["TSK-LEGACY-WORKER"]["opportunity_context"])

        overview = TWS.task_work_overview(conn=self.conn, limit=20, now=self.now)
        waiting = {x["task_id"]: x for x in overview["waiting_ai"]}
        self.assertEqual(waiting["TSK-OPP-WORKER"]["opportunity_context"]["title"], "Worker AO project")
        self.assertIsNone(waiting["TSK-LEGACY-WORKER"]["opportunity_context"])



    def test_timezone_resolved_midnight_cadence_due_is_not_ambiguous(self):
        import email_followup_service as EFS
        self.add_task(
            "TSK-CAD-MIDNIGHT",
            "第7-10天跟进：确认采购范围",
            note="【系统节奏任务 customer-cadence-v2】第7-10天 节点。",
            kind="follow_up",
            due="2026-09-30 00:00",
            is_send=1,
        )
        self.set_structured(
            "TSK-CAD-MIDNIGHT", "no_reply_followup",
            {
                "on_reply": "analyze_reply",
                "on_no_reply": "prepare_followup",
                "on_bounce": "disable_bounced_contact",
                "after_max_attempts": "low_frequency",
                "channel": "email",
                "allow_channel_switch": False,
                "requires_approval": True,
            },
            auto_policy="prepare_followup", max_attempts=4,
        )
        self.conn.execute(
            """UPDATE tasks SET trigger_type='no_reply_at',trigger_at='2026-09-30 00:00'
               WHERE id='TSK-CAD-MIDNIGHT'"""
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,email,is_primary,is_do_not_send)
               VALUES('CON-CAD-MIDNIGHT','CUS-TEST','Buyer','buyer@example.com',1,0)"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-CAD-MIDNIGHT", outbox_id="EML-CAD-MIDNIGHT-ANCHOR",
            sent_at="2026-09-29 09:00:00",
        )
        task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id='TSK-CAD-MIDNIGHT'"
        ).fetchone())
        customer = dict(self.conn.execute(
            "SELECT * FROM customers WHERE id='CUS-TEST'"
        ).fetchone())
        blocker, anchor_at, contact = EFS._block_reason(
            self.conn, task, customer, now=self.now
        )
        self.assertIsNone(blocker)
        self.assertTrue(anchor_at)
        self.assertEqual(contact["id"], "CON-CAD-MIDNIGHT")

    def test_legacy_ambiguous_midnight_task_stops_as_needs_human_instead_of_deferred_loop(self):
        self.add_task(
            "TSK-LEGACY-MIDNIGHT",
            "若无回复，准备一次简短跟进",
            note="legacy imported follow-up without an explicit send clock",
            kind="follow_up",
            due="2026-09-30 00:00",
            is_send=1,
        )
        self.set_structured(
            "TSK-LEGACY-MIDNIGHT", "no_reply_followup",
            {
                "on_reply": "analyze_reply",
                "on_no_reply": "prepare_followup",
                "on_bounce": "disable_bounced_contact",
                "after_max_attempts": "low_frequency",
                "channel": "email",
                "allow_channel_switch": False,
                "requires_approval": True,
            },
            auto_policy="prepare_followup", max_attempts=4,
        )
        self.conn.execute(
            """UPDATE tasks SET next_worker_at='2026-09-30 00:00'
               WHERE id='TSK-LEGACY-MIDNIGHT'"""
        )
        self.conn.commit()
        self._seed_sent_email(
            "TSK-LEGACY-MIDNIGHT", outbox_id="EML-LEGACY-MIDNIGHT-ANCHOR",
            sent_at="2026-09-29 09:00:00",
        )
        out = TWS._draft_items(
            [{"id": "TSK-LEGACY-MIDNIGHT"}], run_id="legacy-midnight-loop-test"
        )
        self.assertEqual(out[0]["id"], "TSK-LEGACY-MIDNIGHT")
        self.assertEqual(out[0]["draft_mode"]["block_reason"], "ambiguous_due_time")
        task = self.conn.execute(
            "SELECT processing_state,next_worker_at FROM tasks WHERE id='TSK-LEGACY-MIDNIGHT'"
        ).fetchone()
        self.assertEqual(task["processing_state"], "needs_human")
        self.assertIsNone(task["next_worker_at"])


if __name__ == "__main__":
    unittest.main()
