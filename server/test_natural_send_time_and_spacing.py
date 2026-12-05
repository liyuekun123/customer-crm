import datetime as dt
import random
import sqlite3
import unittest
from zoneinfo import ZoneInfo

import aq04e_local_send_plan as PLAN
import db
import email_local_hours_policy as LHP
import services as SV

BJ = ZoneInfo("Asia/Shanghai")


class NaturalSendTimeAndSpacingTests(unittest.TestCase):
    def test_scenario_a_before_0930_and_weekend_random_0930_to_1000(self):
        # Friday 10:30 BJ = 04:30 Amsterdam (before 09:30)
        ref = dt.datetime(2026, 10, 23, 10, 30, tzinfo=BJ)
        minutes_seen = set()
        rng = random.Random(42)
        for _ in range(40):
            got = PLAN.proposed("荷兰", ref=ref, rng=rng)
            self.assertEqual(got["tz"], "Europe/Amsterdam")
            self.assertGreaterEqual(got["send_local"], "2026-10-23 09:30")
            self.assertLessEqual(got["send_local"], "2026-10-23 10:00")
            minutes_seen.add(got["send_local"][-5:])
        # Verify genuine natural-minute spread, not always :00 or multiples of 5
        self.assertGreater(len(minutes_seen), 10)
        self.assertTrue(any(int(m.split(":")[1]) % 5 != 0 for m in minutes_seen))

        # Weekend rolls to Monday 09:30-10:00
        wk = PLAN.proposed("泰国", ref=dt.datetime(2026, 10, 24, 8, 0, tzinfo=BJ), rng=random.Random(7))
        self.assertGreaterEqual(wk["send_local"], "2026-10-26 09:30")
        self.assertLessEqual(wk["send_local"], "2026-10-26 10:00")

        # DST transition in Netherlands (Oct 25 DST ends: UTC+2 -> UTC+1, so +7h to Beijing)
        dst_ref = dt.datetime(2026, 10, 23, 23, 10, tzinfo=BJ)
        dst_plan = PLAN.proposed("荷兰", ref=dst_ref, rng=random.Random(11))
        self.assertGreaterEqual(dst_plan["send_local"], "2026-10-26 09:30")
        self.assertLessEqual(dst_plan["send_local"], "2026-10-26 10:00")
        self.assertGreaterEqual(dst_plan["send_at_beijing"], "2026-10-26 16:30")
        self.assertLessEqual(dst_plan["send_at_beijing"], "2026-10-26 17:00")

    def test_scenario_b_in_window_adds_rand_6_to_15_minutes(self):
        # 12:00 BJ = 11:00 Bangkok (inside 09:30-16:00)
        ref = dt.datetime(2026, 10, 23, 12, 0, tzinfo=BJ)
        rng = random.Random(99)
        offsets = set()
        for _ in range(40):
            got = PLAN.proposed("泰国", ref=ref, rng=rng)
            loc = dt.datetime.fromisoformat(got["send_local"])
            diff = int((loc - dt.datetime(2026, 10, 23, 11, 0)).total_seconds() // 60)
            self.assertGreaterEqual(diff, 6)
            self.assertLessEqual(diff, 15)
            offsets.add(diff)
        self.assertGreater(len(offsets), 5)

        # Near cutoff: 16:52 BJ = 15:52 Bangkok -> +6..8 clamped to <= 16:00
        near = PLAN.proposed("泰国", ref=dt.datetime(2026, 10, 23, 16, 52, tzinfo=BJ), rng=random.Random(3))
        self.assertGreaterEqual(near["send_local"], "2026-10-23 15:58")
        self.assertLessEqual(near["send_local"], "2026-10-23 16:00")

        # Past 15:54 (only 5 min before 16:00) -> next workday 09:30-10:00
        late = PLAN.proposed("泰国", ref=dt.datetime(2026, 10, 23, 16, 55, tzinfo=BJ), rng=random.Random(3))
        self.assertGreaterEqual(late["send_local"], "2026-10-26 09:30")
        self.assertLessEqual(late["send_local"], "2026-10-26 10:00")

    def test_same_mailbox_collision_staggers_3_to_8_minutes(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        db.init_db(conn)
        conn.execute("INSERT INTO customers(id,name,country,tz) VALUES('CUS-1','Test GmbH','德国','Europe/Berlin')")
        conn.commit()

        ref = dt.datetime(2026, 12, 5, 18, 0, tzinfo=BJ)  # Saturday -> Monday Germany 09:30-10:00 (16:30-17:00 BJ)
        slots_alex = []
        # Use identical seed to force collisions on the same initial minute!
        for i in range(6):
            plan = PLAN.proposed(
                "德国", "Europe/Berlin", ref=ref, conn=conn,
                mailbox_account_id="mail_alex_lanjing",
                rng=random.Random(1),
            )
            slots_alex.append(plan["send_at_beijing"])
            conn.execute(
                """INSERT INTO email_outbox(id,customer_id,to_addr,subject,body_text,status,send_at_beijing,mailbox_account_id)
                   VALUES(?,'CUS-1','a@b.de','Hi','Body','awaiting_approval',?,'mail_alex_lanjing')""",
                (f"EML-T{i}", plan["send_at_beijing"]),
            )
        conn.commit()
        parsed = sorted(dt.datetime.fromisoformat(s) for s in slots_alex)
        for prev, curr in zip(parsed, parsed[1:]):
            gap_min = (curr - prev).total_seconds() / 60.0
            self.assertGreaterEqual(gap_min, 3.0, f"Collision not avoided: {slots_alex}")

        # Different mailbox should NOT be pushed away by Alex's slots
        iris_plan = PLAN.proposed(
            "德国", "Europe/Berlin", ref=ref, conn=conn,
            mailbox_account_id="mail_iris_other",
            rng=random.Random(1),
        )
        self.assertEqual(iris_plan["send_at_beijing"], slots_alex[0])

    def test_safety_gate_keeps_0900_to_1600_allowed(self):
        self.assertEqual(SV.EMAIL_LOCAL_HHMM, (9, 0))
        self.assertEqual(SV.EMAIL_LATEST_LOCAL_HHMM, (16, 0))


if __name__ == "__main__":
    unittest.main()
