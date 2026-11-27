"""AQ-04F client-local send safety on immutable isolated QA copy."""
from __future__ import annotations
import datetime as dt
import sqlite3
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

import aq04e_local_send_plan as LOCAL
import email_outbox_service as EOS
from scripts.aq04f_apply_local_sendplan import update,QA

BASE=Path(__file__).resolve().parents[1]/"backups/aq04f_local_send_20261023_101602/lanjing_before.db"
BJ=ZoneInfo("Asia/Shanghai")


class AQ04FLocalSendTests(unittest.TestCase):
    def setUp(self):
        src=sqlite3.connect("file:"+str(BASE)+"?mode=ro",uri=True)
        dst=sqlite3.connect(str(QA))
        src.backup(dst)
        src.close();dst.close()

    def connect(self):
        c=sqlite3.connect(str(QA))
        c.row_factory=sqlite3.Row
        return c

    def test_friday_target_is_local_late_workday(self):
        ref=dt.datetime(2026,10,23,10,7,tzinfo=BJ)
        cases={
            "荷兰":("Europe/Amsterdam","2026-10-23 09:00","2026-10-23 15:00"),
            "泰国":("Asia/Bangkok","2026-10-23 09:25","2026-10-23 10:25"),
            "越南":("Asia/Ho_Chi_Minh","2026-10-23 09:25","2026-10-23 10:25"),
        }
        for country,(zone,local,bj) in cases.items():
            with self.subTest(country=country):
                got=LOCAL.proposed(country,ref=ref)
                self.assertEqual((got["tz"],got["send_local"],got["send_at_beijing"]),(zone,local,bj))

    def test_dutch_dstu_and_weekends_are_accounted_for(self):
        # Friday after local work cutoff moves to Monday; DST ends Sunday Oct 25.
        ref=dt.datetime(2026,10,23,23,20,tzinfo=BJ)
        got=LOCAL.proposed("荷兰",ref=ref)
        self.assertEqual(got["send_local"],"2026-10-26 09:00")
        self.assertEqual(got["send_at_beijing"],"2026-10-26 16:00")
        self.assertEqual(got["tz"],"Europe/Amsterdam")

    def test_plan_rejects_unknown_timezone(self):
        with self.assertRaises(ValueError):LOCAL.proposed("fictional-country")

    def test_dry_run_leaves_approved_original_intact(self):
        before=self.connect()
        old=dict(before.execute("SELECT status,approved_content_hash,send_at_beijing FROM email_outbox WHERE id='EML-0029'").fetchone())
        before.close()
        x=update(QA,ref=dt.datetime(2026,10,23,10,7,tzinfo=BJ))
        self.assertEqual(x["mode"],"dry-run")
        after=self.connect()
        now=dict(after.execute("SELECT status,approved_content_hash,send_at_beijing FROM email_outbox WHERE id='EML-0029'").fetchone())
        after.close()
        self.assertEqual(old,now)
        self.assertEqual(old["status"],"approved")

    def test_apply_revokes_only_old_hash_and_sets_local_plan(self):
        out=update(QA,apply=True,ref=dt.datetime(2026,10,23,10,7,tzinfo=BJ))
        self.assertTrue(out["items"]["EML-0029"]["approval_invalidated"])
        conn=self.connect()
        for email,country,expected_bj in (
            ("EML-0027","泰国","2026-10-23 10:25"),
            ("EML-0028","越南","2026-10-23 10:25"),
            ("EML-0029","荷兰","2026-10-23 15:00"),
        ):
            row=dict(conn.execute("SELECT * FROM email_outbox WHERE id=?",(email,)).fetchone())
            self.assertEqual(row["send_at_beijing"],expected_bj)
            self.assertEqual(row["status"],"awaiting_approval")
            self.assertEqual(row["approval_status"],"awaiting_approval")
            self.assertIsNone(row["approved_content_hash"])
            for field in ("sent_at","scheduled_at","smtp_message_id","email_mcp_msgid"):
                self.assertIsNone(row[field])
            self.assertIn("Europe/Amsterdam" if country=="荷兰" else "Asia/",str(conn.execute("SELECT tz FROM customers WHERE id=?",(row["customer_id"],)).fetchone()[0]))
        audit=conn.execute("SELECT count(*) FROM change_log WHERE entity='email_outbox' AND entity_id='EML-0029' AND field='approval_status' AND new_value='awaiting_approval'").fetchone()[0]
        self.assertGreater(audit,0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],29)
        conn.close()

    def test_repeated_application_is_noop(self):
        update(QA,apply=True)
        again=update(QA,apply=True)
        self.assertTrue(all(x.get("already_planned") for x in again["items"].values()))

    def test_pilot_instant_dispatch_blocked_and_work_hours_validated(self):
        update(QA,apply=True,ref=dt.datetime(2026,10,23,10,7,tzinfo=BJ))
        conn=self.connect()
        item=dict(conn.execute("SELECT * FROM email_outbox WHERE id='EML-0029'").fetchone())
        self.assertTrue(LOCAL.dispatch_errors(conn,item,"send_now"))
        self.assertTrue(LOCAL.dispatch_errors(conn,item,"send_now_expired"))
        # Validate the 09:00+ local slot without relying on wall-clock freshness.
        local=dt.datetime.fromisoformat(item["send_at_beijing"]).replace(tzinfo=BJ).astimezone(ZoneInfo("Europe/Amsterdam"))
        self.assertEqual(local.hour,9)
        self.assertEqual(local.minute,0)
        item["send_at_beijing"]="2026-10-23 04:00"
        self.assertTrue(LOCAL.dispatch_errors(conn,item,"schedule"))
        conn.close()

    def test_actual_outbox_presend_policy_rejects_immediate_dispatch(self):
        update(QA,apply=True,ref=dt.datetime(2026,10,23,10,7,tzinfo=BJ))
        conn=self.connect()
        row=dict(conn.execute("SELECT * FROM email_outbox WHERE id='EML-0029'").fetchone())
        row["status"]="approved"
        row["approval_status"]="approved"
        row["approved_content_hash"]=row["content_hash"]
        errors=EOS.pre_send_errors(conn,row,"send_now")
        self.assertTrue(any("客户开发邮件必须按收件人当地工作时间定时，禁止立即发送" in e for e in errors))
        self.assertTrue(any("客户开发邮件必须按收件人当地工作时间定时，禁止立即发送" in e
                            for e in EOS.pre_send_errors(conn,row,"send_now_expired")))
        conn.close()

    def test_nonpilot_is_not_affected_by_extra_gate(self):
        conn=self.connect()
        row=dict(conn.execute("SELECT * FROM email_outbox WHERE id NOT IN ('EML-0027','EML-0028','EML-0029') LIMIT 1").fetchone())
        self.assertEqual(LOCAL.dispatch_errors(conn,row,"send_now"),[])
        conn.close()


if __name__=="__main__":
    unittest.main()
