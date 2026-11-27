"""4193 local-hour policy hot-code drift and six English-country regressions.

All tests use synthetic in-memory/temporary DBs and mock one-use physical
queue calls; they do NOT access the real mail hub or send any email.
"""
import datetime as dt
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock,patch
from zoneinfo import ZoneInfo

from starlette.testclient import TestClient

import email_local_hours_policy as HOURS
import multi_sales_step5_scheduler as SCHEDULER
import multi_sales_step5_unified_app as APP
import multi_sales_step3_outbound as OUTBOUND
import services as SV


class MailHubTimezoneStaleTests(unittest.TestCase):
    LOCAL_TIMES={
        "Ghana": ("Africa/Accra", "2026-11-10 17:10", "09:10"),
        "Uganda": ("Africa/Kampala", "2026-11-10 17:00", "12:00"),
        "Nepal": ("Asia/Kathmandu", "2026-11-10 17:00", "14:45"),
        "Qatar": ("Asia/Qatar", "2026-11-10 17:00", "12:00"),
        "Oman": ("Asia/Muscat", "2026-11-10 18:15", "14:15"),
    }

    def test_english_country_aliases_are_valid_workday_slots(self):
        conn=sqlite3.connect(":memory:")
        conn.row_factory=sqlite3.Row
        conn.execute("CREATE TABLE customers(id TEXT PRIMARY KEY,country TEXT,tz TEXT)")
        self.addCleanup(conn.close)
        for country,(zone,clock,local) in self.LOCAL_TIMES.items():
            with self.subTest(country=country):
                self.assertEqual(SV.tz_for(country),zone)
                conn.execute("DELETE FROM customers")
                conn.execute("INSERT INTO customers VALUES('CUS-SYN',?,NULL)",(country,))
                scheduled=dt.datetime.fromisoformat(clock).replace(tzinfo=ZoneInfo("Asia/Shanghai"))
                self.assertEqual(scheduled.astimezone(ZoneInfo(zone)).strftime("%H:%M"),local)
                row={"customer_id":"CUS-SYN",
                     "send_at_beijing":clock,"reply_to_inbound_id":None,
                     "subject":"Synthetic polymer antioxidant supplier offer"}
                with (patch("lanjing_internal_delivery_selftest.is_selftest",return_value=False),
                      patch("lanjing_web_form_reply_evidence.verified_manual_form_response",return_value=False)):
                    errors=HOURS.plan_errors(conn,row,"dispatch",
                                             ref=scheduled+dt.timedelta(seconds=15))
                self.assertEqual(errors,[],country)

    def test_changed_policy_fails_closed_before_one_use_claim(self):
        with (patch.object(SCHEDULER,"commissioned",return_value=True),
              patch.object(SCHEDULER,"_POLICY_LOADED_STAT",((0,0),)*3),
              patch.object(SCHEDULER,"identities",side_effect=AssertionError(
                  "must not enumerate or claim physical queue")),
              patch.object(OUTBOUND,"dispatch_due",side_effect=AssertionError(
                  "must not consume one-use SMTP queue"))):
            self.assertFalse(SCHEDULER.runtime_policy_current())
            result=SCHEDULER.one_tick(Path("/synthetic/crm"),Path("/synthetic/rt"),None)
            self.assertEqual(result["status"],"policy_reload_required")
            self.assertEqual(result["claimed"],0)
            self.assertEqual(result["smtp_sent"],0)

    def test_changed_policy_blocks_direct_dispatch_before_queue_access(self):
        with (patch.object(SCHEDULER,"runtime_policy_current",return_value=False),
              patch.object(OUTBOUND,"_identity",side_effect=AssertionError(
                  "must not access a live account")),
              patch.object(OUTBOUND.QUEUE,"inspect",side_effect=AssertionError(
                  "must not access durable sending queue"))):
            with self.assertRaisesRegex(
                    OUTBOUND.Stage3OutboundDenied,"reload mail hub"):
                OUTBOUND.dispatch_due(Path("/synthetic/crm"),
                                       Path("/synthetic/rt"),None,
                                       "usr_synthetic","mail_synthetic")

    def test_health_discloses_reload_needed_but_does_not_touch_smtp(self):
        with tempfile.TemporaryDirectory(prefix="synthetic-4193-clock-") as temp:
            db=Path(temp)/"crm.db"
            db.touch()
            pool=MagicMock()
            with (patch.dict(os.environ,{"CRM_TEST_MODE":"1","LANJING_UNIFIED_HUB_PORT":"4195"}),
                  patch.object(SCHEDULER,"commissioned",return_value=False),
                  patch.object(SCHEDULER,"runtime_policy_current",return_value=False)):
                app=APP.create_app(database=db,runtime_root=Path(temp),
                                   legacy_root=Path(temp),pool=pool,synthetic=True)
                with TestClient(app) as client:
                    response=client.get("/health")
                self.assertEqual(response.status_code,503)
                self.assertFalse(response.json()["runtime_policy_current"])
                self.assertTrue(response.json()["scheduler_paused_for_policy_reload"])
                self.assertFalse(response.json()["smtp_automatically_enabled"])

    def test_current_policy_reports_healthy(self):
        self.assertTrue(SCHEDULER.runtime_policy_current())


if __name__=="__main__":
    unittest.main()
