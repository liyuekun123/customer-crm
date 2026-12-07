"""Comprehensive isolated tests for Daily Outreach Planner Phase 2 (items #1-#7)."""
from __future__ import annotations

import datetime
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import aq04e_local_send_plan as AQ04
import daily_outreach_planner as PLANNER
import db
import email_ai_service as EAIS
import email_local_hours_policy as LHP
import market_profile_policy as MARKET
import outreach_priority_service as SCORE
import outreach_weekly_calibration as CAL
import services as SV


class Phase2OutreachTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="phase2-outreach-", suffix=".db")
        os.close(fd)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        db.init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self.path + suffix)
            except OSError:
                pass

    def _add_customer(self, cid, *, name="Test Co", country="德国", tz="Europe/Berlin",
                      owner="usr_alex", status="已发邮件", priority="A", ctype="母粒生产商",
                      first_touch="2026-11-20 10:00:00", last_touch="2026-11-20 10:00:00"):
        self.conn.execute(
            """INSERT INTO customers(id,name,country,tz,owner_user_id,status,priority,
               customer_type,score,first_touch_at,last_touch_at,excluded)
               VALUES(?,?,?,?,?,?,?,?,80,?,?,0)""",
            (cid, name, country, tz, owner, status, priority, ctype, first_touch, last_touch),
        )

    def _add_task(self, tid, cid, *, task_type="no_reply_followup", due="2026-12-03 09:00",
                  state="idle", note="", is_send=1):
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,action,task_type,kind,status,due_date,
               is_send,processing_state,note)
               VALUES(?,?,'Follow up',?,'action','open',?,?,?,?)""",
            (tid, cid, task_type, due, is_send, state, note),
        )

    # ---- #1: 12/5 scheduled auto-activation & instant rollback ----
    def test_auto_mode_activates_on_2026_12_05_and_shadow_overrides(self):
        with patch.dict(os.environ, {
            "CRM_OUTREACH_PLANNER_MODE": "auto",
            "CRM_OUTREACH_PLANNER_ACTIVATE_DATE": "2026-12-05",
        }, clear=False):
            self.assertEqual(PLANNER.mode(datetime.datetime(2026, 12, 3, 13, 0)), "shadow")
            self.assertEqual(PLANNER.mode(datetime.datetime(2026, 12, 4, 23, 59)), "shadow")
            self.assertEqual(PLANNER.mode(datetime.datetime(2026, 12, 5, 0, 0)), "on")
            self.assertEqual(PLANNER.mode(datetime.datetime(2026, 12, 6, 9, 0)), "on")
        with patch.dict(os.environ, {
            "CRM_OUTREACH_PLANNER_MODE": "shadow",
            "CRM_OUTREACH_PLANNER_ACTIVATE_DATE": "2026-12-05",
        }, clear=False):
            self.assertEqual(PLANNER.mode(datetime.datetime(2026, 12, 6, 9, 0)), "shadow")

    # ---- #6: Exclude already awaiting_approval tasks & dual-engine IS NOT DISTINCT FROM ----
    def test_candidate_tasks_excludes_awaiting_approval_and_active_drafts(self):
        self._add_customer("CUS-1", name="Active One")
        self._add_customer("CUS-2", name="Already Drafted")
        self._add_task("TSK-1", "CUS-1", state="idle")
        self._add_task("TSK-2", "CUS-2", state="awaiting_approval")
        self._add_customer("CUS-3", name="Has Outbox Row")
        self._add_task("TSK-3", "CUS-3", state="idle")
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,task_id,to_addr,subject,body_text,status)
               VALUES('EML-1','CUS-3','TSK-3','a@b.com','Hi','Body','awaiting_approval')"""
        )
        self.conn.commit()
        cands = PLANNER.candidate_tasks(
            self.conn, owner_user_id="usr_alex", now=datetime.datetime(2026, 12, 3, 14, 0)
        )
        self.assertEqual([c["id"] for c in cands], ["TSK-1"])

    def test_event_mailbox_scope_clause_supports_null_and_nonnull(self):
        clause = EAIS._event_mailbox_scope_clause("e")
        self.assertIn("IS NOT DISTINCT FROM ?", clause)
        self.assertNotIn(" IS ?", clause)
        self._add_customer("CUS-1")
        self.conn.execute(
            "INSERT INTO events(id,customer_id,channel,direction,event_type,occurred_at_bj) VALUES('EVT-1','CUS-1','note','in','remark','2026-12-03 10:00:00')"
        )
        self.conn.commit()
        rows_none = EAIS._recent_history(self.conn, "CUS-1", None, None)
        rows_val = EAIS._recent_history(self.conn, "CUS-1", None, "mail_alex_lanjing")
        self.assertEqual(len(rows_none), 1)
        self.assertEqual(len(rows_val), 1)

    # ---- #3: First-touch reorder with 40% country cap ----
    def test_reorder_with_country_cap_respects_mode_and_country_diversity(self):
        for i in range(1, 7):
            self._add_customer(f"CUS-DE-{i}", country="德国", tz="Europe/Berlin",
                               priority="A", status="待开发", first_touch=None, last_touch=None)
        self._add_customer("CUS-KR-1", country="韩国", tz="Asia/Seoul",
                           priority="B", status="待开发", first_touch=None, last_touch=None)
        self._add_customer("CUS-JP-1", country="日本", tz="Asia/Tokyo",
                           priority="B", status="待开发", first_touch=None, last_touch=None)
        self.conn.commit()
        rows = [{"customer_id": f"CUS-DE-{i}", "due_date": f"2026-12-0{i}"} for i in range(1, 7)] + [
            {"customer_id": "CUS-KR-1", "due_date": "2026-12-07"},
            {"customer_id": "CUS-JP-1", "due_date": "2026-12-08"},
        ]
        with patch.dict(os.environ, {"CRM_OUTREACH_PLANNER_MODE": "shadow"}):
            same = PLANNER.reorder_with_country_cap(self.conn, rows, batch_slots=5)
            self.assertEqual([r["customer_id"] for r in same], [r["customer_id"] for r in rows])
        with patch.dict(os.environ, {"CRM_OUTREACH_PLANNER_MODE": "on"}):
            ordered = PLANNER.reorder_with_country_cap(
                self.conn, rows, now=datetime.datetime(2026, 12, 3, 12, 0), batch_slots=5
            )
            # cap = max(2, ceil(5*0.4)) = 2 -> head 4 should contain 2 DE + KR + JP before remaining DEs
            head4 = [r["customer_id"] for r in ordered[:4]]
            self.assertEqual(sum(1 for x in head4 if x.startswith("CUS-DE-")), 2)
            self.assertIn("CUS-KR-1", head4)
            self.assertIn("CUS-JP-1", head4)

    # ---- #4: Middle East Fri-Sat weekends + key regional holidays ----
    def test_middle_east_fri_sat_weekend_and_key_holidays(self):
        # 2026-12-04 is Friday, 2026-12-05 is Saturday, 2026-12-06 is Sunday
        fri = datetime.date(2026, 12, 4)
        sat = datetime.date(2026, 12, 5)
        sun = datetime.date(2026, 12, 6)
        self.assertFalse(MARKET.is_workday(fri, "沙特"))
        self.assertFalse(MARKET.is_workday(sat, "沙特"))
        self.assertTrue(MARKET.is_workday(sun, "沙特"))
        self.assertEqual(SV.next_workday(fri, "沙特"), sun)
        # Germany: Friday workday, Sat/Sun weekend
        self.assertTrue(MARKET.is_workday(fri, "德国"))
        self.assertFalse(MARKET.is_workday(sun, "德国"))
        # Diwali 2026-11-08 (Sun) & 2026-11-09 (Mon) in India
        self.assertEqual(MARKET.key_holiday(datetime.date(2026, 11, 9), "印度"), "Diwali")
        self.assertFalse(SV.is_workday(datetime.date(2026, 11, 9), "印度"))
        self.assertTrue(SV.is_workday(datetime.date(2026, 11, 10), "印度"))
        # Eid al-Fitr 2026-03-20..22 in Saudi Arabia -> next workday Mon 2026-03-23
        self.assertEqual(MARKET.key_holiday(datetime.date(2026, 3, 22), "沙特"), "Eid al-Fitr")
        self.assertEqual(SV.next_workday(datetime.date(2026, 3, 20), "沙特"), datetime.date(2026, 3, 23))
        # Chinese New Year 2026-02-16..21 in Vietnam
        self.assertEqual(MARKET.key_holiday(datetime.date(2026, 2, 17), "越南"), "Chinese New Year")
        self.assertFalse(SV.is_workday(datetime.date(2026, 2, 17), "越南"))
        # AQ04 proposed skips Saudi Friday -> lands on Sunday 09:30-10:00 Riyadh
        ref_fri = datetime.datetime(2026, 12, 4, 15, 0)  # Friday 10:00 Riyadh
        plan = AQ04.proposed("沙特", "Asia/Riyadh", ref=ref_fri)
        self.assertEqual(plan["local_date"], "2026-12-06")
        self.assertGreaterEqual(plan["send_local"], "2026-12-06 09:30")
        self.assertLessEqual(plan["send_local"], "2026-12-06 10:00")
        # Email local hours policy accepts Sunday 10:00 Riyadh for Saudi Arabia, rejects Friday 10:00
        self._add_customer("CUS-SA", country="沙特", tz="Asia/Riyadh")
        self.conn.commit()
        err_sun = LHP.plan_errors(
            self.conn,
            {"customer_id": "CUS-SA", "send_at_beijing": "2026-12-06 15:00", "reply_to_inbound_id": None},
            "approve",
            ref=datetime.datetime(2026, 12, 3, 12, 0),
        )
        err_fri = LHP.plan_errors(
            self.conn,
            {"customer_id": "CUS-SA", "send_at_beijing": "2026-12-04 15:00", "reply_to_inbound_id": None},
            "approve",
            ref=datetime.datetime(2026, 12, 3, 12, 0),
        )
        self.assertEqual(err_sun, [])
        self.assertTrue(err_fri)

    # ---- #5: Market-based WhatsApp advisory on follow-up 2/3 ----
    def test_whatsapp_advisory_only_for_step2_3_in_wa_markets(self):
        self._add_customer("CUS-IN", country="印度", tz="Asia/Kolkata")
        self._add_customer("CUS-DE", country="德国", tz="Europe/Berlin")
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,email,whatsapp,verify_result) VALUES('CON-1','CUS-IN','Raj','r@in.co','+919876543210','通过')"
        )
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,email,whatsapp,verify_result) VALUES('CON-2','CUS-DE','Max','m@de.co','+4915123456789','通过')"
        )
        self.conn.commit()
        now = datetime.datetime(2026, 12, 3, 12, 0)
        sigs = SCORE.load_signals(self.conn, ["CUS-IN", "CUS-DE"], now=now)
        in_cust = dict(self.conn.execute("SELECT * FROM customers WHERE id='CUS-IN'").fetchone())
        de_cust = dict(self.conn.execute("SELECT * FROM customers WHERE id='CUS-DE'").fetchone())

        s2_in = SCORE.score({"task_type": "no_reply_followup", "note": "[cadence_step=2]"}, in_cust, sigs["CUS-IN"], now=now)
        self.assertEqual(s2_in["channel_recommendation"]["recommended_channel"], "whatsapp")
        self.assertTrue(s2_in["channel_recommendation"]["advisory_only"])
        self.assertFalse(s2_in["channel_recommendation"]["auto_switch"])
        self.assertIn("recommend_whatsapp", s2_in["reasons"])

        s1_in = SCORE.score({"task_type": "no_reply_followup", "note": "[cadence_step=1]"}, in_cust, sigs["CUS-IN"], now=now)
        self.assertEqual(s1_in["channel_recommendation"]["recommended_channel"], "email")

        s2_de = SCORE.score({"task_type": "no_reply_followup", "note": "[cadence_step=2]"}, de_cust, sigs["CUS-DE"], now=now)
        self.assertEqual(s2_de["channel_recommendation"]["recommended_channel"], "email")

    # ---- #7: Customer payment history overrides country default q_pay + weekly calibration ----
    def test_customer_payment_history_overrides_market_default_q_pay(self):
        self._add_customer("CUS-IN-GOOD", country="印度", tz="Asia/Kolkata")
        self._add_customer("CUS-DE-LATE", country="德国", tz="Europe/Berlin")
        self.conn.execute(
            """INSERT INTO quotes(id,customer_id,product_code,price,actual_payment_terms,payment_on_time,created_at)
               VALUES('QUO-1','CUS-IN-GOOD','AO-1010',2.5,'30% TT + 70% BL',1,'2026-11-25 10:00:00')"""
        )
        self.conn.execute(
            """INSERT INTO sales_opportunities(id,customer_id,title,stage,actual_payment_terms,payment_on_time,created_at,updated_at)
               VALUES('OPP-1','CUS-DE-LATE','DE Deal','won','Net 30',0,'2026-11-25 10:00:00','2026-11-25 10:00:00')"""
        )
        self.conn.commit()
        now = datetime.datetime(2026, 12, 3, 12, 0)
        sigs = SCORE.load_signals(self.conn, ["CUS-IN-GOOD", "CUS-DE-LATE"], now=now)
        in_row = dict(self.conn.execute("SELECT * FROM customers WHERE id='CUS-IN-GOOD'").fetchone())
        de_row = dict(self.conn.execute("SELECT * FROM customers WHERE id='CUS-DE-LATE'").fetchone())
        r_in = SCORE.score({"task_type": "no_reply_followup"}, in_row, sigs["CUS-IN-GOOD"], now=now)
        r_de = SCORE.score({"task_type": "no_reply_followup"}, de_row, sigs["CUS-DE-LATE"], now=now)
        self.assertEqual(r_in["breakdown"]["q_pay_source"], "customer_payment_on_time")
        self.assertGreater(r_in["breakdown"]["q_pay"], 1.0)
        self.assertEqual(r_de["breakdown"]["q_pay_source"], "customer_payment_overdue")
        self.assertLess(r_de["breakdown"]["q_pay"], 0.8)

    def test_weekly_calibration_shrinkage_and_atomic_write(self):
        self._add_customer("CUS-IN-1", country="印度", tz="Asia/Kolkata")
        for i in range(1, 5):
            self.conn.execute(
                """INSERT INTO email_outbox(id,customer_id,to_addr,subject,body_text,status,sent_at,created_at)
                   VALUES(?, 'CUS-IN-1', 'a@in.co', 'Hi', 'Body', 'sent', '2026-12-01 10:00:00', '2026-12-01 09:00:00')""",
                (f"EML-S-{i}",),
            )
        # 2 overdue payments -> shrinks downward conservatively, never jumps to extreme
        for i in range(1, 3):
            self.conn.execute(
                """INSERT INTO quotes(id,customer_id,product_code,price,payment_on_time,created_at)
                   VALUES(?, 'CUS-IN-1', 'AO-1010', 2.4, 0, '2026-12-01 11:00:00')""",
                (f"QUO-L-{i}",),
            )
        self.conn.commit()
        now = datetime.datetime(2026, 12, 3, 12, 0)
        rep = CAL.compute_report(self.conn, days=30, now=now)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["acceptance"]["payment_anomalies_total"], 2)
        in_m = rep["by_market"]["IN"]
        self.assertEqual(in_m["sent_emails"], 4)
        self.assertEqual(in_m["per_100"]["quotes"], 50.0)
        # Shrunk q_pay stays bounded near low-priority baseline 0.50 (not overreacting to 2 samples)
        self.assertLessEqual(in_m["calibrated_q_pay"], 0.65)
        self.assertGreaterEqual(in_m["calibrated_q_pay"], 0.50)
        # Atomic apply + weekly idempotency
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "market_profiles.json"
            res1 = CAL.maybe_run_weekly(self.conn, now=now, target_path=target)
            self.assertTrue(res1["applied"])
            self.assertTrue(target.is_file())
            saved = json.loads(target.read_text(encoding="utf-8"))
            self.assertIn("IN", saved["markets"])
            res2 = CAL.maybe_run_weekly(self.conn, now=now, target_path=target)
            self.assertEqual(res2["skipped"], "already_calibrated_this_week")

    def test_weekly_calibration_idempotent_across_six_consecutive_weeks(self):
        self._add_customer("CUS-IN-IDEM", country="印度", tz="Asia/Kolkata")
        for i in range(1, 16):
            self.conn.execute(
                """INSERT INTO email_outbox(id,customer_id,to_addr,subject,body_text,status,sent_at,created_at)
                   VALUES(?, 'CUS-IN-IDEM', 'a@in.co', 'Hi', 'Body', 'sent', '2026-12-01 10:00:00', '2026-12-01 09:00:00')""",
                (f"EML-IDEM-{i}",),
            )
        for i in range(1, 4):
            self.conn.execute(
                """INSERT INTO quotes(id,customer_id,product_code,price,payment_on_time,created_at)
                   VALUES(?, 'CUS-IN-IDEM', 'AO-1010', 2.4, 0, '2026-12-01 11:00:00')""",
                (f"QUO-IDEM-{i}",),
            )
        self.conn.commit()
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "market_profiles.json"
            with patch.dict(os.environ, {"CRM_MARKET_PROFILES_FILE": str(target)}, clear=False):
                weekly_q: list[float] = []
                weekly_pm: list[float] = []
                base_now = datetime.datetime(2026, 12, 3, 12, 0)
                for w in range(6):
                    run_now = base_now + datetime.timedelta(weeks=w)
                    CAL.apply_calibration(self.conn, days=90, now=run_now, target_path=target)
                    prof = MARKET.profile_for("印度")
                    weekly_q.append(prof["q_pay"])
                    weekly_pm.append(prof["progress_multiplier"])
                # Zero compounding drift: all 6 consecutive weeks produce identical values
                self.assertEqual(len(set(weekly_q)), 1, f"q_pay drifted across weeks: {weekly_q}")
                self.assertEqual(len(set(weekly_pm)), 1, f"progress_multiplier drifted: {weekly_pm}")
                self.assertLess(weekly_q[0], 0.8)
                # Confirm progress_multiplier feeds into priority scoring
                in_cust = dict(self.conn.execute("SELECT * FROM customers WHERE id='CUS-IN-IDEM'").fetchone())
                scored = SCORE.score({"task_type": "no_reply_followup"}, in_cust, {}, now=base_now)
                self.assertEqual(scored["breakdown"]["progress_multiplier"], weekly_pm[0])

    def test_dec_26_boxing_day_excludes_us_ca_latam(self):
        d26 = datetime.date(2026, 12, 26)
        self.assertIsNone(MARKET.key_holiday(d26, "美国"))
        self.assertIsNone(MARKET.key_holiday(d26, "加拿大"))
        self.assertIsNone(MARKET.key_holiday(d26, "巴西"))
        self.assertIsNone(MARKET.key_holiday(d26, "墨西哥"))
        self.assertEqual(MARKET.key_holiday(d26, "英国"), "Boxing Day")
        self.assertEqual(MARKET.key_holiday(d26, "德国"), "Boxing Day")
        self.assertEqual(MARKET.key_holiday(d26, "澳大利亚"), "Boxing Day")
        # Dec 25 remains a holiday across all Christmas-lull markets
        self.assertEqual(MARKET.key_holiday(datetime.date(2026, 12, 25), "美国"), "Christmas/New Year")

    def test_payment_on_time_validation_on_opportunity(self):
        import opportunity_service as OS
        self._add_customer("CUS-VAL")
        self.conn.execute(
            """INSERT INTO sales_opportunities(id,customer_id,title,stage,created_at,updated_at)
               VALUES('OPP-VAL','CUS-VAL','Deal','won','2026-12-01 10:00:00','2026-12-01 10:00:00')"""
        )
        self.conn.commit()
        ok = OS.update_opportunity(self.conn, "OPP-VAL", {"payment_on_time": 1, "actual_payment_terms": "30% TT + 70% BL"})
        self.assertEqual(ok["payment_on_time"], 1)
        with self.assertRaises(OS.OpportunityError):
            OS.update_opportunity(self.conn, "OPP-VAL", {"payment_on_time": 2})
        with self.assertRaises(OS.OpportunityError):
            OS.update_opportunity(self.conn, "OPP-VAL", {"payment_on_time": -1})

    def test_target_market_national_public_holidays_auto_skip(self):
        from zoneinfo import ZoneInfo
        # Italy: Dec 8 (Immaculate Conception) is a national holiday -> skips to Dec 9
        self.assertEqual(MARKET.key_holiday(datetime.date(2026, 12, 8), "意大利"), "Immaculate Conception")
        self.assertFalse(SV.is_workday(datetime.date(2026, 12, 8), "意大利"))
        self.assertEqual(SV.next_workday(datetime.date(2026, 12, 8), "意大利"), datetime.date(2026, 12, 9))
        # Send plan calculated on Dec 8 morning Rome time must advance to Dec 9
        ref_dec8 = datetime.datetime(2026, 12, 8, 15, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        plan_it = SV.send_plan("意大利", "Europe/Rome", ref=ref_dec8)
        self.assertTrue(plan_it["email_local"].startswith("2026-12-09 "), plan_it)

        # Spain / Austria / Portugal also observe Dec 8
        for c in ("西班牙", "奥地利", "葡萄牙"):
            self.assertFalse(SV.is_workday(datetime.date(2026, 12, 8), c), c)

        # Gregorian Easter-derived holidays (2026 Easter Sunday is April 5)
        self.assertEqual(MARKET.key_holiday(datetime.date(2026, 4, 3), "德国"), "Good Friday")
        self.assertEqual(MARKET.key_holiday(datetime.date(2026, 4, 6), "意大利"), "Easter Monday")
        self.assertEqual(MARKET.key_holiday(datetime.date(2026, 5, 14), "法国"), "Ascension Day")

        # Key APAC & US national holidays
        self.assertEqual(MARKET.key_holiday(datetime.date(2026, 9, 25), "韩国"), "Chuseok")
        self.assertEqual(MARKET.key_holiday(datetime.date(2026, 10, 9), "韩国"), "Hangul Day")
        self.assertEqual(MARKET.key_holiday(datetime.date(2026, 4, 30), "越南"), "Reunification Day")
        self.assertEqual(MARKET.key_holiday(datetime.date(2026, 8, 31), "马来西亚"), "Merdeka Day")
        self.assertEqual(MARKET.key_holiday(datetime.date(2026, 8, 9), "新加坡"), "National Day")
        self.assertEqual(MARKET.key_holiday(datetime.date(2026, 11, 26), "美国"), "Thanksgiving Day")

        # email_local_hours_policy reports specific holiday name if scheduled on Dec 8 in Italy
        import email_local_hours_policy as HOURS
        self._add_customer("CUS-IT-HOL", country="意大利")
        row = {
            "id": "EML-IT-HOL",
            "customer_id": "CUS-IT-HOL",
            "to_addr": "info@example.it",
            "send_at_beijing": "2026-12-08 16:45",
            "reply_to_inbound_id": None,
            "ai_metadata_json": "{}",
        }
        errs = HOURS.plan_errors(self.conn, row, "approve", ref=datetime.datetime(2026, 12, 7, 15, 0, tzinfo=ZoneInfo("Asia/Shanghai")))
        self.assertTrue(any("Immaculate Conception" in e for e in errs), errs)


if __name__ == "__main__":
    unittest.main()
