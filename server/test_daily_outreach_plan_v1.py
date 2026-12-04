"""Daily outreach plan v1 + cadence v3 (owner-approved 2026-12-03).

Synthetic customers only; temporary SQLite; no network, no Provider, no send.
"""
import datetime
import os
import tempfile
import unittest
import unittest.mock

import db
import cadence_policy_v3 as CV3
import communication_stage_projector as STAGE
import customer_cadence_service as CCS
import daily_outreach_planner as PLANNER
import market_profile_policy as MARKET
import outreach_priority_service as SCORE


class MarketProfileTests(unittest.TestCase):
    def test_mixed_language_country_names_normalise(self):
        for raw, code in (("印度", "IN"), ("India", "IN"), ("UAE", "AE"), ("阿联酋", "AE"),
                          ("埃及", "EG"), ("Egypt", "EG"), ("South Korea", "KR"),
                          ("türkiye", "TR"), ("United States", "US"), ("kr", "KR")):
            self.assertEqual(MARKET.iso2(raw), code, raw)
        self.assertIsNone(MARKET.iso2(None))

    def test_owner_approved_payment_defaults(self):
        india = MARKET.profile_for("印度")
        self.assertIn("预付30%", india["default_terms"])
        self.assertIn("信用保险", india["default_terms"])
        self.assertEqual(india["quote_precondition"], "confirm_payment_terms_before_first_quote")
        self.assertEqual(india["q_pay"], 0.50)
        self.assertEqual(india["cadence_speed"], "low_priority")
        self.assertEqual(india["cadence_factor"], 1.6)
        self.assertEqual(india["strategic_tier"], "low_priority")
        for country in ("韩国", "新加坡", "德国", "意大利", "马来西亚", "越南", "波兰"):
            profile = MARKET.profile_for(country)
            self.assertGreaterEqual(profile["q_pay"], 1.15, country)
            self.assertEqual(profile["cadence_speed"], "normal", country)
            self.assertEqual(profile["strategic_tier"], "focus", country)
            self.assertIsNone(profile["quote_precondition"], country)
        self.assertEqual(MARKET.profile_for(None)["market_group"], "unknown")
        self.assertEqual(MARKET.profile_for("沙特阿拉伯")["weekend"], "fri_sat")

    def test_christmas_lull_only_for_affected_markets(self):
        de, india = MARKET.profile_for("德国"), MARKET.profile_for("印度")
        self.assertEqual(MARKET.seasonal_state(de, datetime.date(2026, 12, 22)), "lull")
        self.assertEqual(MARKET.seasonal_state(de, datetime.date(2027, 1, 3)), "lull")
        self.assertEqual(MARKET.seasonal_state(de, datetime.date(2026, 12, 3)), "pre_lull")
        self.assertIsNone(MARKET.seasonal_state(de, datetime.date(2027, 1, 12)))
        self.assertIsNone(MARKET.seasonal_state(india, datetime.date(2026, 12, 22)))

    def test_override_file_is_bounded(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            handle.write('{"markets":{"IN":{"q_pay":9,"cadence_speed":"warp","strategy_notes":"x",'
                         '"unknown_field":1}}}')
        try:
            with unittest.mock.patch.dict(os.environ, {"CRM_MARKET_PROFILES_FILE": handle.name}):
                profile = MARKET.profile_for("India")
            self.assertEqual(profile["q_pay"], 1.2)
            self.assertEqual(profile["cadence_speed"], "low_priority")
            self.assertEqual(profile["strategy_notes"], "x")
            self.assertNotIn("unknown_field", profile)
        finally:
            os.unlink(handle.name)


class CadencePolicyV3Tests(unittest.TestCase):
    def test_tier_b_neutral_market_keeps_legacy_schedule(self):
        self.assertEqual(CV3.offsets_for("B", 1.0), (CV3.LEGACY_OFFSETS, CV3.LEGACY_GAPS))

    def test_tier_and_market_scale_monotonic(self):
        a_fast, _ = CV3.offsets_for("A", 0.85)
        d_slow, _ = CV3.offsets_for("D", 1.2)
        self.assertEqual(a_fast[0], 3)
        self.assertTrue(all(x < y for x, y in zip(a_fast, a_fast[1:])))
        self.assertGreater(d_slow[0], CV3.LEGACY_OFFSETS[0])

    def test_stamp_round_trip_and_legacy_fallback(self):
        policy = {"tier": "A", "market": "IN", "offsets": (3, 9, 20, 51), "gaps": (3, 4, 9, 26)}
        note = "x" + CV3.stamp(policy) + CV3.step_marker(2)
        parsed = CV3.from_note(note)
        self.assertEqual(parsed["offsets"], (3, 9, 20, 51))
        self.assertEqual(parsed["gaps"], (3, 4, 9, 26))
        self.assertEqual(CV3.step_from_note(note), 2)
        self.assertEqual(CV3.policy_for_task("old note")["offsets"], CV3.LEGACY_OFFSETS)

    def test_disable_flag_restores_legacy(self):
        with unittest.mock.patch.dict(os.environ, {"CRM_CADENCE_V3": "0"}):
            policy = CV3.policy_for(None, {"country": "印度", "account_tier": "A"})
        self.assertEqual(policy["offsets"], CV3.LEGACY_OFFSETS)
        self.assertFalse(policy["stamped"])

    def test_projector_uses_task_stamp_offset(self):
        task = {"task_type": "no_reply_followup",
                "note": "第3天[cadence_v3:tier=A;market=IN;o=3,9,20,51;g=3,4,9,26][cadence_step=1]"}
        self.assertEqual(STAGE.task_stage(task), "NO_REPLY_D7")
        self.assertEqual(STAGE._task_offset(task, "NO_REPLY_D7"), 3)
        self.assertEqual(STAGE._task_offset({"note": ""}, "NO_REPLY_D15"), 15)


class _DbCase(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="outreach-plan-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = self.path
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        self.conn.execute(
            "INSERT OR IGNORE INTO crm_users(id,username,display_name,role,status) "
            "VALUES('usr_test','plan_fixture','Fixture Sales','sales','active')")

    def tearDown(self):
        self.conn.close()
        db.DB_PATH = self.old_db_path
        if os.path.exists(self.path):
            os.unlink(self.path)

    def customer(self, cid, *, country="印度", status="已发邮件", tier=None, owner="usr_test",
                 first="2026-11-20 10:00:00", priority=None, ctype="masterbatch"):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,country,priority,account_tier,customer_type,
                   owner_user_id,first_touch_at,last_touch_at,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (cid, f"Fake {cid}", status, country, priority, tier, ctype, owner, first, first,
             now, now))

    def task(self, tid, cid, *, due="2026-12-03 09:00", task_type="no_reply_followup"):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,action,due_date,kind,status,is_send,task_type,
                   created_at,updated_at)
               VALUES(?,?,?,?,'follow_up','open',1,?,?,?)""",
            (tid, cid, "fake follow-up", due, task_type, now, now))


class CadenceCreationTests(_DbCase):
    def test_manual_tier_a_focus_and_low_priority_india_cadence(self):
        # Focus market (Korea) Tier A stays crisp (D4), while low-priority India Tier A scales slower (D6).
        self.customer("CUS-KR", country="韩国", tier="A", first="2026-10-01 12:00:00")
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,occurred_at_bj,
                   subject,body,created_at)
               VALUES('EVT-KR','CUS-KR','email','out','首轮开发','2026-10-01 12:00:00','S','B',
                      '2026-10-01 12:00:00')""")
        self.customer("CUS-IN", country="印度", tier="A", first="2026-10-01 12:00:00")
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,occurred_at_bj,
                   subject,body,created_at)
               VALUES('EVT-IN','CUS-IN','email','out','首轮开发','2026-10-01 12:00:00','S','B',
                      '2026-10-01 12:00:00')""")
        self.conn.commit()
        out_kr = CCS.ensure_customer_task(self.conn, "CUS-KR",
                                          as_of=datetime.datetime(2026, 10, 2, 9, 0))
        out_in = CCS.ensure_customer_task(self.conn, "CUS-IN",
                                          as_of=datetime.datetime(2026, 10, 2, 9, 0))
        self.assertTrue(out_kr["created"])
        self.assertEqual(out_kr["stage"], "第4天")
        self.assertTrue(out_in["created"])
        self.assertEqual(out_in["stage"], "第6天")
        note = self.conn.execute("SELECT note FROM tasks WHERE id=?", (out_in["task_id"],)).fetchone()[0]
        self.assertIn("[cadence_v3:tier=A;market=IN;o=6,16,38,96;", note)
        self.assertIn("[cadence_step=1]", note)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)


class PlannerTests(_DbCase):
    NOW = datetime.datetime(2026, 12, 3, 11, 0)

    def item(self, tid, lane, score, country="印度", deferred=None):
        return {"task_id": tid, "lane": lane, "score": score, "country": country,
                "deferred_reason": deferred, "reasons": []}

    def test_hot_leads_first_then_lane_quotas_and_country_cap(self):
        scored = ([self.item("H1", "L0", 10)]
                  + [self.item(f"I{i}", "L1", 90 - i) for i in range(10)]
                  + [self.item(f"K{i}", "L2", 50 - i, country="韩国") for i in range(5)]
                  + [self.item(f"M{i}", "L1", 40 - i, country="马来西亚") for i in range(4)]
                  + [self.item("C1", "L3", 5, country="德国")])
        selected, deferred = PLANNER.allocate(scored, 9)
        ids = [x["task_id"] for x in selected]
        self.assertEqual(ids[0], "H1")
        self.assertEqual(len(selected), 9)
        india = sum(1 for x in selected if x["country"] == "印度" and x["lane"] != "L0")
        self.assertLessEqual(india, 1)  # 10% low-priority cap: max(1, floor(8 * 0.10)) = 1
        self.assertIn("C1", ids)  # L3 gets its rotation slot
        self.assertTrue(any(x["task_id"].startswith("K") for x in selected))
        self.assertEqual(len(deferred), len(scored) - 9)

    def test_low_priority_india_capped_at_2_of_25_when_focus_markets_exist(self):
        scored = ([self.item(f"I{i}", "L1", 95 - i, country="印度") for i in range(15)]
                  + [self.item(f"K{i}", "L1", 80 - i, country="韩国") for i in range(8)]
                  + [self.item(f"M{i}", "L2", 75 - i, country="马来西亚") for i in range(8)]
                  + [self.item(f"V{i}", "L2", 70 - i, country="越南") for i in range(8)]
                  + [self.item(f"D{i}", "L1", 85 - i, country="德国") for i in range(8)])
        selected, _ = PLANNER.allocate(scored, 25)
        self.assertEqual(len(selected), 25)
        india = sum(1 for x in selected if x["country"] == "印度")
        self.assertEqual(india, 2)  # floor(25 * 0.10) = 2

    def test_country_cap_relaxes_instead_of_idling(self):
        scored = [self.item(f"I{i}", "L1", 50 - i) for i in range(6)]
        selected, _ = PLANNER.allocate(scored, 5)
        self.assertEqual(len(selected), 5)

    def test_seasonal_deferral_and_zero_capacity(self):
        scored = [self.item("X", "L2", 99, deferred="seasonal_lull"), self.item("H", "L0", 1)]
        selected, deferred = PLANNER.allocate(scored, 0)
        self.assertEqual(selected, [])
        self.assertEqual({x["defer"] for x in deferred}, {"seasonal_lull", "capacity"})

    def test_build_plan_scores_hot_lead_and_market_context(self):
        self.customer("CUS-HOT", country="韩国", status="已回复")
        self.customer("CUS-IN", country="印度")
        self.customer("CUS-NEW", country="德国", status="待开发", first=None)
        self.task("T1", "CUS-HOT")
        self.task("T2", "CUS-IN")
        self.task("T3", "CUS-NEW", task_type="first_touch")
        self.conn.commit()
        plan = PLANNER.build_plan(self.conn, owner_user_id="usr_test", now=self.NOW, capacity=3)
        lanes = {x["customer_id"]: x["lane"] for x in plan["selected"]}
        self.assertEqual(lanes, {"CUS-HOT": "L0", "CUS-IN": "L1", "CUS-NEW": "L2"})
        india = next(x for x in plan["selected"] if x["customer_id"] == "CUS-IN")
        self.assertIn("confirm_payment_terms_before_first_quote", india["reasons"])
        self.assertIn("预付30%", india["market"]["default_terms"])
        german = next(x for x in plan["selected"] if x["customer_id"] == "CUS-NEW")
        self.assertIn("pre_lull_window", german["reasons"])
        self.assertEqual(plan["send_permission"], "none")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)

    def test_reorder_only_in_on_mode(self):
        self.customer("CUS-COLD", country="印度")
        self.customer("CUS-HOT", country="韩国", status="已回复")
        self.conn.commit()
        rows = [{"customer_id": "CUS-COLD", "due_date": "2026-12-01"},
                {"customer_id": "CUS-HOT", "due_date": "2026-12-02"}]
        with unittest.mock.patch.dict(os.environ, {"CRM_OUTREACH_PLANNER_MODE": "shadow"}):
            self.assertEqual(PLANNER.reorder(self.conn, rows), rows)
        with unittest.mock.patch.dict(os.environ, {"CRM_OUTREACH_PLANNER_MODE": "on"}):
            ordered = PLANNER.reorder(self.conn, rows, now=self.NOW)
        self.assertEqual(ordered[0]["customer_id"], "CUS-HOT")

    def test_payment_quality_weights_but_never_excludes(self):
        sig = {"role_points": 10, "best_role": "procurement"}
        kr = SCORE.score({}, {"status": "已发邮件", "country": "韩国", "first_touch_at": "x"},
                         sig, now=self.NOW)
        india = SCORE.score({}, {"status": "已发邮件", "country": "印度", "first_touch_at": "x"},
                            sig, now=self.NOW)
        self.assertGreater(kr["score"], india["score"])
        self.assertGreater(india["score"], 0)
        self.assertIsNone(india["deferred_reason"])


class HotLeadReserveTests(_DbCase):
    def test_reserve_blocks_cold_only_in_on_mode(self):
        import approval_budget_service as ABS
        self.customer("CUS-COLD")
        self.customer("CUS-HOT", status="已回复")
        self.conn.commit()
        out = {"caps": {"email": 25}, "remaining": {"email": 5}}
        with unittest.mock.patch.dict(os.environ, {"CRM_OUTREACH_PLANNER_MODE": "shadow"}):
            self.assertIsNone(ABS.hot_lead_reserve_block(self.conn, out, "email", "CUS-COLD"))
        with unittest.mock.patch.dict(os.environ, {"CRM_OUTREACH_PLANNER_MODE": "on"}):
            blocked = ABS.hot_lead_reserve_block(self.conn, out, "email", "CUS-COLD")
            self.assertEqual(blocked["reserve"], 8)
            self.assertIsNone(ABS.hot_lead_reserve_block(self.conn, out, "email", "CUS-HOT"))
            roomy = {"caps": {"email": 25}, "remaining": {"email": 9}}
            self.assertIsNone(ABS.hot_lead_reserve_block(self.conn, roomy, "email", "CUS-COLD"))
            self.assertIsNone(ABS.hot_lead_reserve_block(self.conn, out, "whatsapp", "CUS-COLD"))


if __name__ == "__main__":
    unittest.main()
