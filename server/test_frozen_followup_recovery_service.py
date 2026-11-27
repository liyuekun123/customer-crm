import datetime
import os
import tempfile
import unittest
from unittest import mock

import db
import frozen_followup_recovery_service as RECOVERY


class FrozenFollowupRecoveryTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="frozen-followup-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        # Notifications are timestamped by the DB's actual Beijing clock.
        self.now = datetime.datetime.now(
            datetime.timezone(datetime.timedelta(hours=8)))

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def add_frozen(self, number, *, state="blocked", reason=None):
        tid = f"TSK-FROZEN-{number}"
        cid = f"CUS-FROZEN-{number}"
        mark = "2026-11-10 10:00:00"
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES(?,?,'已发邮件',?,?)""",
            (cid, f"Synthetic Buyer {number}", mark, mark),
        )
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,action,due_date,status,kind,
                     is_send,task_type,processing_state,created_at,updated_at)
               VALUES(?,?,'D7 follow-up','2026-11-12 10:00:00',
                      'open','follow_up',1,'no_reply_followup',
                      'loop_frozen',?,?)""",
            (tid, cid, mark, mark),
        )
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,to_addr,subject,body_text,
                     status,approval_status,smtp_message_id,sent_at,created_at,updated_at)
               VALUES(?,?,?,'Original','Hello','sent','approved',?,
                      '2026-11-10 10:00:00',?,?)""",
            (f"EML-FROZEN-{number}", cid, f"buyer{number}@example.test",
             f"<sent-{number}@example.test>", mark, mark),
        )
        self.conn.execute(
            """INSERT INTO email_followup_generation(
                     id,task_id,customer_id,provider,prompt_version,input_hash,
                     status,block_reason,created_at,updated_at)
               VALUES(?,?,?,'synthetic','test-v1',?,?,?,?,?)""",
            (f"FUP-FROZEN-{number}", tid, cid, f"synthetic-hash-{number}", state,
             reason or ("approval_cap_reached:email_pending_approval_cap"
                        if state == "blocked" else None), mark, mark),
        )
        self.conn.commit()
        return tid, cid

    def test_default_rollout_is_disabled_and_read_only(self):
        tid, _ = self.add_frozen(1)
        snapshot = RECOVERY.preview(self.conn)
        self.assertEqual(snapshot["counts"]["capacity_recovery_ready"], 1)
        with mock.patch.dict(os.environ, {RECOVERY.ENABLE_ENV: "0"}):
            out = RECOVERY.autonomous_recover(self.conn, now=self.now)
        self.assertFalse(out["enabled"])
        self.assertEqual(out["recovered"], 0)
        self.assertEqual(
            self.conn.execute(
                "SELECT processing_state FROM tasks WHERE id=?", (tid,)
            ).fetchone()[0], "loop_frozen"
        )

    def test_owner_enabled_lane_respects_current_daily_limit(self):
        for number in range(1, 30):
            self.add_frozen(number)
        before_email = self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox"
        ).fetchone()[0]
        with mock.patch.dict(os.environ, {RECOVERY.ENABLE_ENV: "1"}):
            result = RECOVERY.autonomous_recover(self.conn, now=self.now)
            self.conn.commit()
            again = RECOVERY.autonomous_recover(self.conn, now=self.now)
        expected=RECOVERY.daily_recovery_limit(self.now.strftime("%Y-%m-%d"))
        if expected is None:
            expected=RECOVERY.MAX_PER_PASS
        self.assertEqual(result["recovered"], expected)
        self.assertEqual(result["daily_limit"],
                         RECOVERY.daily_recovery_limit(self.now.strftime("%Y-%m-%d")))
        # Since Nov 20 the documented owner policy has no daily ceiling;
        # the next pass may consume the remaining tasks, subject to its own cap.
        second_expected=(min(29-expected,RECOVERY.MAX_PER_PASS)
                         if result["daily_limit"] is None else 0)
        self.assertEqual(again["recovered"], second_expected)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE processing_state='loop_frozen'"
            ).fetchone()[0], 29-expected-second_expected
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
            before_email,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM crm_notifications "
                "WHERE kind='worker_loop_recovered'"
            ).fetchone()[0], expected+second_expected
        )

    def test_staged_limits_are_independent_of_normal_due_tasks(self):
        self.assertEqual(RECOVERY.daily_recovery_limit("2026-11-15"), 10)
        self.assertEqual(RECOVERY.daily_recovery_limit("2026-11-16"), 10)
        self.assertEqual(RECOVERY.daily_recovery_limit("2026-11-17"), 25)
        self.assertEqual(RECOVERY.daily_recovery_limit("2026-11-19"), 25)
        self.assertIsNone(RECOVERY.daily_recovery_limit("2026-11-20"))

    def test_after_twentieth_no_daily_cap_but_each_pass_bounded(self):
        for number in range(1, 27):
            self.add_frozen(number)
        with mock.patch.dict(os.environ, {RECOVERY.ENABLE_ENV: "1"}):
            first = RECOVERY.autonomous_recover(
                self.conn, now=datetime.datetime(2026, 11, 20, 10)
            )
            self.conn.commit()
            second = RECOVERY.autonomous_recover(
                self.conn, now=datetime.datetime(2026, 11, 20, 11)
            )
        self.assertIsNone(first["daily_limit"])
        self.assertEqual(first["recovered"], RECOVERY.MAX_PER_PASS)
        self.assertEqual(second["recovered"], 1)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE processing_state='loop_frozen'"
            ).fetchone()[0], 0
        )

    def test_product_grade_or_seo_headline_is_not_a_company(self):
        _, grade_cid = self.add_frozen(21)
        _, title_cid = self.add_frozen(22)
        self.conn.execute("UPDATE customers SET name='ao-168' WHERE id=?", (grade_cid,))
        self.conn.execute(
            "UPDATE customers SET name='Antioxidant Masterbatch Manufacturer & Supplier in Ahmedabad' WHERE id=?",
            (title_cid,),
        )
        self.conn.commit()
        view = RECOVERY.preview(self.conn)
        self.assertEqual(view["counts"]["identity_requires_review"], 2)
        with mock.patch.dict(os.environ, {RECOVERY.ENABLE_ENV: "1"}):
            out = RECOVERY.autonomous_recover(self.conn, now=self.now)
        self.assertEqual(out["recovered"], 0)

    def test_ramp_pauses_if_recovered_task_has_unapproved_send(self):
        tid, cid = self.add_frozen(31)
        with mock.patch.dict(os.environ, {RECOVERY.ENABLE_ENV: "1"}):
            self.assertEqual(RECOVERY.autonomous_recover(self.conn, now=self.now)["recovered"], 1)
        self.conn.commit()
        stamp=self.conn.execute("""SELECT created_at FROM crm_notifications
            WHERE dedupe_key=?""",("worker-loop-recovered:"+tid,)).fetchone()[0]
        self.conn.execute("""INSERT INTO email_outbox(id,customer_id,task_id,
            to_addr,subject,body_text,status,created_at,updated_at)
            VALUES('EML-UNAPPROVED',?,?,'buyer@example.test','Oops','Text',
                   'sent',?,?)""",(cid,tid,stamp,stamp))
        self.conn.commit()
        self.assertEqual(RECOVERY.ramp_quality_check(self.conn)["problems"],
                         {"unapproved_followup_sent":1})
        with mock.patch.dict(os.environ, {RECOVERY.ENABLE_ENV: "1"}):
            result=RECOVERY.autonomous_recover(
                self.conn,now=datetime.datetime(2026,11,17,12))
        self.assertEqual(result["daily_limit"],10)
        self.assertFalse(result["ramp_quality"]["ok"])

    def test_review_or_existing_draft_is_not_automatically_recovered(self):
        _, review_cid = self.add_frozen(8, state="needs_review")
        _, draft_cid = self.add_frozen(9)
        self.conn.execute(
            """INSERT INTO email_outbox(
                id,customer_id,to_addr,subject,body_text,status,
                approval_status,created_at,updated_at)
                VALUES('EML-ACTIVE',?,'buyer@example.test','Draft','Text',
                    'awaiting_approval','awaiting_approval',
                    '2026-11-12 10:00:00','2026-11-12 10:00:00')""",
            (draft_cid,),
        )
        self.conn.commit()
        preview = RECOVERY.preview(self.conn)
        self.assertEqual(preview["counts"]["needs_evidence_review"], 1)
        self.assertEqual(preview["counts"]["existing_email_draft"], 1)
        with mock.patch.dict(os.environ, {RECOVERY.ENABLE_ENV: "1"}):
            result = RECOVERY.autonomous_recover(self.conn, now=self.now)
        self.assertEqual(result["recovered"], 0)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE processing_state='loop_frozen'"
            ).fetchone()[0], 2
        )

    def test_only_obsolete_origin_keyword_review_can_reenter_worker(self):
        old_id, _ = self.add_frozen(41, state="needs_review")
        real_id, _ = self.add_frozen(42, state="needs_review")
        self.conn.execute(
            "UPDATE email_followup_generation SET risk_flags_json=? WHERE task_id=?",
            ('["missing_china_origin"]', old_id))
        self.conn.execute(
            "UPDATE email_followup_generation SET risk_flags_json=? WHERE task_id=?",
            ('["thread_missing","missing_china_origin"]', real_id))
        before = self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0]
        preview = RECOVERY.preview(self.conn)
        self.assertEqual(preview["counts"]["obsolete_origin_only_review"], 1)
        self.assertEqual(preview["counts"]["needs_evidence_review"], 1)
        with mock.patch.dict(os.environ, {RECOVERY.ENABLE_ENV: "1"}):
            done = RECOVERY.recover_legacy_review_holds(
                self.conn, now=datetime.datetime.now(
                    datetime.timezone(datetime.timedelta(hours=8))))
            self.conn.commit()
            again = RECOVERY.recover_legacy_review_holds(self.conn)
        self.assertEqual(done["recovered"],1)
        self.assertEqual(again["recovered"],0)
        self.assertEqual(self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id=?",
            (old_id,)).fetchone()[0], "idle")
        self.assertEqual(self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id=?",
            (real_id,)).fetchone()[0], "loop_frozen")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0], before)

    def test_review_recovery_daily_bound(self):
        for n in range(50,58):
            task_id,_ = self.add_frozen(n, state="needs_review")
            self.conn.execute(
                "UPDATE email_followup_generation SET risk_flags_json=? WHERE task_id=?",
                ('["missing_china_origin"]',task_id))
        with mock.patch.dict(os.environ, {RECOVERY.ENABLE_ENV: "1"}):
            result = RECOVERY.recover_legacy_review_holds(self.conn)
            self.conn.commit()
            again = RECOVERY.recover_legacy_review_holds(self.conn)
        self.assertEqual(result["recovered"],RECOVERY.REVIEW_REPAIR_LIMIT_PER_DAY)
        self.assertEqual(again["recovered"],0)


if __name__ == "__main__":
    unittest.main()
