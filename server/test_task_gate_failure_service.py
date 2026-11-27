import datetime
import os
import tempfile
import unittest

import db
import task_gate_failure_service as F
import task_gate_service as TGS
import task_work_service as TWS


class GateFailureFinalizationTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="gate-final-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = self.path
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(
                 id,name,domain,country,tz,status,created_at,updated_at
               ) VALUES(
                 'CUS-F1','Finalization Test','final.example','印度','Asia/Kolkata',
                 '跟进中',?,?
               )""",
            (now, now),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        db.DB_PATH = self.old_db_path
        if os.path.exists(self.path):
            os.unlink(self.path)

    def add_exhausted(self, tid="TSK-F1", gate_type="no_contact"):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,priority,note,status,
                 created_at,updated_at,is_send,processing_state,task_type,
                 attempt_index,max_attempts,next_worker_at
               ) VALUES(
                 ?,'CUS-F1','Agent停在人工门禁',?,'action','A',
                 '人工门禁','open',?,?,0,'needs_human','human_review',0,3,?
               )""",
            (tid, now[:16], now, now, now[:16]),
        )
        gate = TGS.upsert_gate(
            self.conn,
            task_id=tid,
            gate_type=gate_type,
            gate_source="test",
            evidence={"reason": "exhaust me"},
            actor="test",
        )
        self.conn.execute(
            """UPDATE task_gates
               SET schedule_version='gate-recovery-v1',
                   attempt_count=3,max_attempts=3,
                   next_check_at=NULL,
                   last_recovery_at='2026-10-01 10:00:00',
                   last_result='still_blocked',
                   exhausted_at='2026-10-01 10:00:00',
                   updated_at='2026-10-01 10:00:00'
               WHERE id=?""",
            (gate["id"],),
        )
        self.conn.commit()
        return tid

    def test_finalize_exhausted_pauses_customer_and_sets_manual_review_metadata(self):
        tid = self.add_exhausted()
        out = F.finalize_exhausted(self.conn, tid, actor="test")
        self.conn.commit()
        self.assertTrue(out["finalized"])
        self.assertEqual(out["reason"], "paused_manual_review")
        self.assertEqual(out["customer_status_after"], "暂停")
        self.assertFalse(out["automatic_retry"])
        self.assertFalse(out["approved"])
        self.assertFalse(out["scheduled"])
        self.assertFalse(out["sent"])

        customer = self.conn.execute(
            "SELECT * FROM customers WHERE id='CUS-F1'"
        ).fetchone()
        self.assertEqual(customer["status"], "暂停")

        gate = TGS.current_gate(self.conn, tid)
        self.assertEqual(gate["attempt_count"], 3)
        self.assertEqual(gate["final_disposition"], "paused_manual_review")
        self.assertEqual(gate["last_research_at"], "2026-10-01 10:00:00")
        self.assertEqual(gate["next_retry_at"], "2026-12-30 10:00:00")
        self.assertEqual(gate["paused_from_status"], "跟进中")
        self.assertIsNotNone(gate["finalized_at"])

        task = self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (tid,)
        ).fetchone()
        self.assertEqual(task["processing_state"], "needs_human")
        self.assertIsNone(task["due_date"])
        self.assertIsNone(task["next_worker_at"])

        notice = self.conn.execute(
            """SELECT * FROM crm_notifications
               WHERE dedupe_key=?""",
            (f"gate-recovery-exhausted:{tid}",),
        ).fetchone()
        self.assertIsNotNone(notice)
        self.assertEqual(notice["occurrence_count"], 1)
        self.assertIn("no_contact", notice["body"])
        self.assertIn("still_blocked", notice["body"])
        self.assertIn("exhaust me", notice["body"])
        self.assertIn("3/3", notice["body"])
        self.assertEqual(out["business_reason"], "exhaust me")
        self.assertEqual(out["last_recovery_result"], "still_blocked")
        self.assertTrue(out["recovery_hint"])

    def test_finalize_is_idempotent_and_does_not_duplicate_pause_or_notice(self):
        tid = self.add_exhausted()
        first = F.finalize_exhausted(self.conn, tid, actor="test")
        self.conn.commit()
        self.assertTrue(first["finalized"])
        second = F.finalize_exhausted(self.conn, tid, actor="test")
        self.conn.commit()
        self.assertFalse(second["finalized"])
        self.assertEqual(second["reason"], "already_finalized")
        self.assertEqual(
            self.conn.execute(
                """SELECT COUNT(*) FROM change_log
                   WHERE entity='customers' AND entity_id='CUS-F1'
                     AND field='status' AND new_value='暂停'"""
            ).fetchone()[0],
            1,
        )
        notice = self.conn.execute(
            "SELECT occurrence_count FROM crm_notifications WHERE dedupe_key=?",
            (f"gate-recovery-exhausted:{tid}",),
        ).fetchone()
        self.assertEqual(notice["occurrence_count"], 1)

    def test_existing_hard_stop_is_never_downgraded_to_pause(self):
        self.conn.execute(
            "UPDATE customers SET status='不再开发' WHERE id='CUS-F1'"
        )
        tid = self.add_exhausted("TSK-F-HARD")
        out = F.finalize_exhausted(self.conn, tid, actor="test")
        self.conn.commit()
        self.assertTrue(out["finalized"])
        self.assertEqual(out["reason"], "hard_stop_unchanged")
        self.assertEqual(out["customer_status_after"], "不再开发")
        gate = TGS.current_gate(self.conn, tid)
        self.assertEqual(gate["final_disposition"], "hard_stop_unchanged")
        self.assertIsNone(gate["next_retry_at"])
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM customers WHERE id='CUS-F1'"
            ).fetchone()["status"],
            "不再开发",
        )

    def test_preview_is_read_only_and_90_day_retry_is_manual_only(self):
        tid = self.add_exhausted("TSK-F-PREV")
        before = dict(self.conn.execute(
            """SELECT * FROM task_gates WHERE task_id=? AND status='open'""",
            (tid,),
        ).fetchone())
        plan = F.preview(limit=20)
        after = dict(self.conn.execute(
            """SELECT * FROM task_gates WHERE task_id=? AND status='open'""",
            (tid,),
        ).fetchone())
        self.assertEqual(before, after)
        item = next(x for x in plan["items"] if x["task_id"] == tid)
        self.assertEqual(item["next_retry_at"], "2026-12-30 10:00:00")
        self.assertTrue(item["would_pause"])
        self.assertFalse(item["automatic_retry"])

    def test_new_verified_email_can_reactivate_without_creating_outbox(self):
        tid = self.add_exhausted("TSK-F-RE")
        F.finalize_exhausted(self.conn, tid, actor="test")
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,role_class,email,email_mx,
                 verify_result,is_do_not_send,is_primary,is_fallback,source
               ) VALUES(
                 'CON-F-NEW','CUS-F1','Buyer','Procurement','采购',
                 'buyer@final.example',1,'通过',0,1,0,'manual verified'
               )"""
        )
        self.conn.commit()

        out = F.reactivate_if_new_evidence(
            self.conn, tid, actor="test"
        )
        self.conn.commit()
        self.assertTrue(out["reactivated"])
        self.assertEqual(out["evidence"]["kind"], "verified_email")
        self.assertEqual(out["customer_status"], "跟进中")
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM customers WHERE id='CUS-F1'"
            ).fetchone()["status"],
            "跟进中",
        )
        rows = [
            dict(r) for r in self.conn.execute(
                "SELECT * FROM task_gates WHERE task_id=? ORDER BY created_at,id",
                (tid,),
            )
        ]
        self.assertEqual(len(rows), 2)
        old_gate = next(x for x in rows if x["id"] == out["old_gate_id"])
        self.assertEqual(old_gate["status"], "resolved")
        self.assertEqual(old_gate["final_disposition"], "reactivated_new_evidence")
        open_gate = next(x for x in rows if x["status"] == "open")
        self.assertEqual(open_gate["attempt_count"], 0)
        self.assertEqual(open_gate["gate_source"], "p4.5_new_evidence")
        self.assertIsNotNone(open_gate["next_check_at"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],
            0,
        )

    def test_reactivation_without_new_evidence_stays_paused(self):
        tid = self.add_exhausted("TSK-F-NONE")
        F.finalize_exhausted(self.conn, tid, actor="test")
        self.conn.commit()
        out = F.reactivate_if_new_evidence(
            self.conn, tid, actor="test"
        )
        self.assertFalse(out["reactivated"])
        self.assertEqual(out["reason"], "no_new_verified_channel")
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM customers WHERE id='CUS-F1'"
            ).fetchone()["status"],
            "暂停",
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM task_gates WHERE task_id=? AND status='open'",
                (tid,),
            ).fetchone()[0],
            1,
        )

    def test_authoritative_timezone_can_reactivate_paused_gate(self):
        self.conn.execute("UPDATE customers SET tz=NULL WHERE id='CUS-F1'")
        tid = self.add_exhausted("TSK-F-TZ", "no_timezone")
        F.finalize_exhausted(self.conn, tid, actor="test")
        self.conn.execute(
            "UPDATE customers SET tz='Asia/Kolkata' WHERE id='CUS-F1'"
        )
        self.conn.commit()

        out = F.reactivate_if_new_evidence(self.conn, tid, actor="test")
        self.conn.commit()
        self.assertTrue(out["reactivated"])
        self.assertEqual(out["evidence"]["kind"], "authoritative_timezone")
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM customers WHERE id='CUS-F1'"
            ).fetchone()["status"],
            "跟进中",
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            0,
        )

    def test_registered_whatsapp_can_reactivate_paused_gate(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,country,target_country,country_validation_status,
                 website,domain,discovery_status,total_score,crm_customer_id,
                 created_at,updated_at
               ) VALUES(
                 'PRO-F-WA','Finalization Test','印度','印度','confirmed',
                 'https://final.example','final.example','promoted_to_crm',70,
                 'CUS-F1',?,?
               )""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,name,job_title,role_type,phone,whatsapp,
                 wa_lookup_status,wa_checked_at,wa_lookup_source,
                 source_type,source_url,confidence,verification_status,
                 is_primary,is_fallback,created_at,updated_at
               ) VALUES(
                 'PC-F-WA','PRO-F-WA','WA Buyer','Procurement','procurement',
                 '+919876543210','+919876543210','registered',?,'test_bridge',
                 'company_contact_page','https://final.example/contact',.9,
                 'accepted',1,0,?,?
               )""",
            (now, now, now),
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,role_class,phone,whatsapp,
                 is_primary,is_fallback,is_do_not_send,source,verify_result,notes
               ) VALUES(
                 'CON-F-WA','CUS-F1','WA Buyer','Procurement','采购',
                 '+919876543210','+919876543210',1,0,0,'Prospect Promotion','通过',
                 'Prospect PRO-F-WA / contact PC-F-WA'
               )"""
        )
        tid = self.add_exhausted("TSK-F-WA", "no_confirmed_whatsapp")
        F.finalize_exhausted(self.conn, tid, actor="test")
        self.conn.commit()

        out = F.reactivate_if_new_evidence(self.conn, tid, actor="test")
        self.conn.commit()
        self.assertTrue(out["reactivated"])
        self.assertEqual(out["evidence"]["kind"], "accepted_whatsapp")
        self.assertEqual(out["evidence"]["contact_id"], "CON-F-WA")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],
            0,
        )

    def test_provider_recovery_evidence_reopens_only_for_real_retry(self):
        tid = self.add_exhausted("TSK-F-PROV", "provider_failure")
        F.finalize_exhausted(self.conn, tid, actor="test")
        self.conn.commit()

        blocked = F.reactivate_if_new_evidence(self.conn, tid, actor="test")
        self.assertFalse(blocked["reactivated"])
        self.assertEqual(blocked["reason"], "real_provider_probe_required")

        out = F.reactivate_if_new_evidence(
            self.conn,
            tid,
            actor="test",
            external_evidence={
                "kind": "provider_recovered",
                "ref": "manual-healthcheck-1",
            },
        )
        self.conn.commit()
        self.assertTrue(out["reactivated"])
        self.assertEqual(out["evidence"]["kind"], "provider_recovered")
        self.assertTrue(
            out["evidence"]["requires_real_retry_after_reactivation"]
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],
            0,
        )

    def test_today_overview_keeps_finalized_gate_visible_for_human_review(self):
        tid = self.add_exhausted("TSK-F-TODAY")
        F.finalize_exhausted(self.conn, tid, actor="test")
        self.conn.commit()
        out = TWS.task_work_overview(conn=self.conn, limit=20)
        row = next(x for x in out["human"] if x["task_id"] == tid)
        self.assertEqual(
            row["category"],
            "Recovery 已耗尽 / 暂停待人工复核",
        )


if __name__ == "__main__":
    unittest.main()
