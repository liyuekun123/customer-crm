import datetime
import unittest
from zoneinfo import ZoneInfo

import services as SV


class SendPlanTimingTests(unittest.TestCase):
    def test_before_customer_workday_uses_same_day_0900(self):
        # 2026-09-30 16:36 Beijing = 04:36 America/New_York (EDT).
        ref = datetime.datetime(2026, 9, 30, 16, 36, tzinfo=ZoneInfo("Asia/Shanghai"))
        plan = SV.send_plan("美国", "America/New_York", ref=ref)
        self.assertEqual(plan["email_local"], "2026-09-30 09:00")
        self.assertEqual(plan["email_bj"], "2026-09-30 21:00")

    def test_inside_customer_work_window_uses_today_not_next_day(self):
        # 2026-10-01 01:10 Beijing = 2026-09-30 13:10 America/New_York.
        ref = datetime.datetime(2026, 10, 1, 1, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
        plan = SV.send_plan("美国", "America/New_York", ref=ref)
        self.assertEqual(plan["email_local"], "2026-09-30 13:25")
        self.assertEqual(plan["email_bj"], "2026-10-01 01:25")

    def test_after_local_cutoff_moves_to_next_workday(self):
        # 2026-10-01 04:30 Beijing = 2026-09-30 16:30 America/New_York.
        ref = datetime.datetime(2026, 10, 1, 4, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
        plan = SV.send_plan("美国", "America/New_York", ref=ref)
        self.assertEqual(plan["email_local"], "2026-10-01 09:00")
        self.assertEqual(plan["email_bj"], "2026-10-01 21:00")

    def test_english_country_names_reuse_canonical_timezone_mapping(self):
        self.assertEqual(SV.tz_for("Brazil"), "America/Sao_Paulo")
        self.assertEqual(SV.tz_for("UAE"), "Asia/Dubai")
        self.assertEqual(SV.tz_for("South Africa"), "Africa/Johannesburg")
        self.assertEqual(SV.tz_for("Saudi Arabia"), "Asia/Riyadh")



if __name__ == "__main__":
    unittest.main()
