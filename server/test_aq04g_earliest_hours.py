"""AQ-04G workday 09:00+ preference, old-plan migration and one-click refresh.

All mutable tests operate on a pristine copied production snapshot, never on
the live Lanjing DB or its Email MCP transport.
"""
from __future__ import annotations
import datetime as dt
import json
import sqlite3
import unittest
from unittest.mock import patch
from pathlib import Path
from zoneinfo import ZoneInfo

import aq04e_local_send_plan as PLAN
import aq04g_send_time_refresh as REFRESH
import email_outbox_service as EOS
import router_email as EMAIL_ROUTER
from fastapi import HTTPException
from scripts.aq04g_replan_first_touch import QA,update

ROOT=Path(__file__).resolve().parents[1]
BASE=ROOT/"backups/aq04g_earliest_hours_20261023_103132/lanjing_before.db"
BJ=ZoneInfo("Asia/Shanghai")


class AQ04GEarliestBusinessHoursTests(unittest.TestCase):
    def setUp(self):
        source=sqlite3.connect("file:"+str(BASE)+"?mode=ro",uri=True)
        target=sqlite3.connect(str(QA))
        source.backup(target)
        target.close();source.close()

    def connect(self):
        db=sqlite3.connect(str(QA))
        db.row_factory=sqlite3.Row
        return db

    def test_before_nine_dutch_friday_uses_0900_not_1530(self):
        ref=dt.datetime(2026,10,23,10,30,tzinfo=BJ)
        result=PLAN.proposed("荷兰",ref=ref)
        self.assertEqual(result["send_local"],"2026-10-23 09:00")
        self.assertEqual(result["send_at_beijing"],"2026-10-23 15:00")
        self.assertEqual(result["tz"],"Europe/Amsterdam")
        self.assertEqual(result["policy"],PLAN.POLICY)

    def test_already_working_thailand_and_vietnam_use_soonest_safe_slot(self):
        ref=dt.datetime(2026,10,23,10,30,tzinfo=BJ)
        for country in ("泰国","越南"):
            with self.subTest(country=country):
                got=PLAN.proposed(country,ref=ref)
                self.assertEqual(got["send_local"],"2026-10-23 09:45")
                self.assertEqual(got["send_at_beijing"],"2026-10-23 10:45")

    def test_near_0900_reserves_real_lead_time(self):
        # 09:58 Beijing = 08:58 Bangkok; 09:00 would give only 2 minutes.
        ref=dt.datetime(2026,10,23,9,58,tzinfo=BJ)
        got=PLAN.proposed("泰国",ref=ref)
        self.assertEqual(got["send_local"],"2026-10-23 09:15")
        self.assertEqual(got["send_at_beijing"],"2026-10-23 10:15")

    def test_cutoff_and_saturday_move_to_next_workday(self):
        ref=dt.datetime(2026,10,23,16,30,tzinfo=BJ) # Thai 15:30, soonest 15:45
        got=PLAN.proposed("泰国",ref=ref)
        self.assertEqual(got["send_local"],"2026-10-23 15:45")
        late=dt.datetime(2026,10,23,17,1,tzinfo=BJ) # Thai 16:01 -> Monday
        x=PLAN.proposed("泰国",ref=late)
        self.assertEqual(x["send_local"],"2026-10-26 09:00")
        weekend=PLAN.proposed("泰国",ref=dt.datetime(2026,10,24,8,0,tzinfo=BJ))
        self.assertEqual(weekend["send_local"],"2026-10-26 09:00")

    def test_netherlands_dstu_on_october_26(self):
        ref=dt.datetime(2026,10,23,23,10,tzinfo=BJ)
        plan=PLAN.proposed("荷兰",ref=ref)
        self.assertEqual(plan["send_local"],"2026-10-26 09:00")
        self.assertEqual(plan["send_at_beijing"],"2026-10-26 16:00")

    def test_unrecognized_country_fails_closed(self):
        with self.assertRaises(ValueError):PLAN.proposed("unknown-planet")

    def test_dryrun_keeps_old_policy_and_approvals_unchanged(self):
        db=self.connect()
        before=[tuple(x) for x in db.execute("select id,status,send_at_beijing,content_hash from email_outbox where id in ('EML-0027','EML-0028','EML-0029')")]
        db.close()
        result=update(QA,apply=False,ref=dt.datetime(2026,10,23,10,30,tzinfo=BJ))
        self.assertTrue(result["no_outbound"])
        db=self.connect()
        after=[tuple(x) for x in db.execute("select id,status,send_at_beijing,content_hash from email_outbox where id in ('EML-0027','EML-0028','EML-0029')")]
        db.close()
        self.assertEqual(before,after)

    def test_replan_three_unqueued_drafts_preserves_text_contact_and_status(self):
        db=self.connect()
        old={x["id"]:dict(x) for x in db.execute("select * from email_outbox where id in ('EML-0027','EML-0028','EML-0029')")}
        db.close()
        result=update(QA,apply=True,ref=dt.datetime(2026,10,23,10,30,tzinfo=BJ))
        expected={'EML-0027':'2026-10-23 10:45',
                  'EML-0028':'2026-10-23 10:45',
                  'EML-0029':'2026-10-23 15:00'}
        db=self.connect()
        for mid,time in expected.items():
            now=dict(db.execute("select * from email_outbox where id=?",(mid,)).fetchone())
            self.assertEqual(now["send_at_beijing"],time)
            self.assertEqual(now["status"],"awaiting_approval")
            self.assertEqual(now["approval_status"],"awaiting_approval")
            self.assertIsNone(now["sent_at"])
            self.assertIsNone(now["scheduled_at"])
            self.assertEqual(now["body_text"],old[mid]["body_text"])
            self.assertEqual(now["to_addr"],old[mid]["to_addr"])
            self.assertEqual(now["subject"],old[mid]["subject"])
            self.assertEqual(now["content_hash"],EOS.compute_content_hash(now))
            self.assertEqual(json.loads(now["ai_metadata_json"])["local_send_policy"],PLAN.POLICY)
        self.assertEqual(db.execute("select count(*) from email_outbox").fetchone()[0],29)
        db.close()
        self.assertTrue(result["commercial_counts_unchanged"])

    def test_replay_is_idempotent_no_second_time_change(self):
        update(QA,apply=True,ref=dt.datetime(2026,10,23,10,30,tzinfo=BJ))
        replay=update(QA,apply=True,ref=dt.datetime(2026,10,24,12,0,tzinfo=BJ))
        self.assertEqual({x["status"] for x in replay["items"].values()},{"already_updated"})

    def test_no_modification_when_message_is_already_scheduled(self):
        db=self.connect()
        db.execute("UPDATE email_outbox SET status='scheduled',scheduled_at='2026-10-23 11:00:00' WHERE id='EML-0029'")
        db.commit();db.close()
        with self.assertRaises(ValueError):update(QA,apply=True)
        db=self.connect()
        self.assertEqual(db.execute("select send_at_beijing from email_outbox where id='EML-0027'").fetchone()[0],"2026-10-23 16:30")
        db.close()

    def test_refresh_expired_time_updates_without_approval_or_scheduling(self):
        update(QA,apply=True,ref=dt.datetime(2026,10,23,10,30,tzinfo=BJ))
        db=self.connect()
        row=dict(db.execute("select * from email_outbox where id='EML-0027'").fetchone())
        db.execute("BEGIN IMMEDIATE")
        result=REFRESH.refresh(db,"EML-0027",row["content_hash"],"not_found",
                               ref=dt.datetime(2026,10,23,10,48,tzinfo=BJ))
        db.commit()
        self.assertEqual(result["send_local"],"2026-10-23 10:05")
        self.assertEqual(result["send_at_beijing"],"2026-10-23 11:05")
        after=dict(db.execute("select * from email_outbox where id='EML-0027'").fetchone())
        self.assertEqual(after["status"],"awaiting_approval")
        self.assertIsNone(after["approved_at"])
        self.assertIsNone(after["scheduled_at"])
        self.assertEqual(after["content_hash"],EOS.compute_content_hash(after))
        db.close()

    def test_api_one_click_recalculates_expired_without_sending(self):
        # Frozen 08:00 Beijing snapshot -> Thailand 09:00 (10:00 Beijing).
        # It has expired on today's actual production clock.
        update(QA,apply=True,ref=dt.datetime(2026,10,23,8,0,tzinfo=BJ))
        conn=self.connect()
        old=dict(conn.execute("select * from email_outbox where id='EML-0027'").fetchone())
        conn.close()
        body=EMAIL_ROUTER.EmailDispatchIn(expected_content_hash=old["content_hash"])
        def safe_conn():
            c=sqlite3.connect(str(QA))
            c.row_factory=sqlite3.Row
            return c
        with patch.object(EMAIL_ROUTER,"get_conn",side_effect=safe_conn):
            with patch.object(EMAIL_ROUTER.EMC,"job",return_value={"status":"not_found"}):
                result=EMAIL_ROUTER.refresh_local_first_touch_time("EML-0027",body)
                self.assertTrue(result["updated"])
                self.assertFalse(result["sent"] or result["scheduled"])
                db=self.connect()
                x=dict(db.execute("select * from email_outbox where id='EML-0027'").fetchone())
                self.assertEqual(x["status"],"awaiting_approval")
                self.assertIsNone(x["scheduled_at"])
                self.assertEqual(x["content_hash"],EOS.compute_content_hash(x))
                db.close()

    def test_api_blocks_refresh_when_external_job_not_found_unproven(self):
        update(QA,apply=True,ref=dt.datetime(2026,10,23,8,0,tzinfo=BJ))
        conn=self.connect()
        row=dict(conn.execute("select * from email_outbox where id='EML-0027'").fetchone())
        conn.close()
        body=EMAIL_ROUTER.EmailDispatchIn(expected_content_hash=row["content_hash"])
        def safe_conn():
            c=sqlite3.connect(str(QA))
            c.row_factory=sqlite3.Row
            return c
        with patch.object(EMAIL_ROUTER,"get_conn",side_effect=safe_conn):
            with patch.object(EMAIL_ROUTER.EMC,"job",return_value={"status":"scheduled"}):
                with self.assertRaises(HTTPException) as e:
                    EMAIL_ROUTER.refresh_local_first_touch_time("EML-0027",body)
                self.assertEqual(e.exception.status_code,409)

    def test_refresh_rejects_old_hash_and_ambiguous_external_job(self):
        update(QA,apply=True,ref=dt.datetime(2026,10,23,10,30,tzinfo=BJ))
        db=self.connect()
        row=dict(db.execute("select * from email_outbox where id='EML-0027'").fetchone())
        after=dt.datetime(2026,10,23,10,50,tzinfo=BJ)
        with self.assertRaises(ValueError):
            REFRESH.refresh(db,"EML-0027","stale","not_found",ref=after)
        with self.assertRaises(ValueError):
            REFRESH.refresh(db,"EML-0027",row["content_hash"],"scheduled",ref=after)
        db.close()


if __name__=="__main__":unittest.main()
