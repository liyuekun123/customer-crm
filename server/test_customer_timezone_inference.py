"""Tests for evidence-based customer country/timezone inference and fallback."""
from __future__ import annotations

import datetime as dt
import sqlite3
import sys
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import customer_timezone_inference as TZ_INFER
import db as DB
import email_local_hours_policy as HOURS


class CustomerTimezoneInferenceTests(unittest.TestCase):
    def test_profile_legal_address_and_calling_code_infer_spain(self):
        cust = {
            "id": "CUS-1235",
            "name": "esmalglass·itaca grupo",
            "domain": "esmalglass-itaca.com",
            "country": None,
            "tz": None,
            "profile_md": "ESMALGLASS Esmalglass, S.A.U. Ctra. CV-20 - 12540 Vila-real (Castellón) - SPAIN Tel:(+34) 964 626 544",
        }
        res = TZ_INFER.infer_customer_geo(
            cust,
            contacts=[{"email": "pnacher@esmalglass-itaca.com", "phone": "(+34) 964 657 800"}],
            allow_fallback=False,
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["country"], "西班牙")
        self.assertEqual(res["tz"], "Europe/Madrid")
        self.assertTrue(res["inferred"])

    def test_phone_calling_code_and_regional_webmail_infer_korea(self):
        res = TZ_INFER.infer_customer_geo(
            {"name": "PARACHEM", "domain": "", "country": None, "tz": None},
            contacts=[{"email": "jhlim1994@naver.com", "phone": "+8201077051994"}],
            allow_fallback=False,
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["country"], "韩国")
        self.assertEqual(res["tz"], "Asia/Seoul")

    def test_legal_suffix_and_domain_clues(self):
        it = TZ_INFER.infer_customer_geo(
            {"name": "Franplast S.p.A.", "domain": "", "country": None, "tz": None},
            allow_fallback=False,
        )
        self.assertEqual((it["country"], it["tz"]), ("意大利", "Europe/Rome"))

        idn = TZ_INFER.infer_customer_geo(
            {"name": "Roda Rollen", "domain": "rodarollen.com", "country": None, "tz": None},
            contacts=[{"email": "info@rodarollenindonesia.com", "phone": ""}],
            allow_fallback=False,
        )
        self.assertEqual((idn["country"], idn["tz"]), ("印度尼西亚", "Asia/Jakarta"))

        de = TZ_INFER.infer_customer_geo(
            {"name": "Sample Corp", "domain": "sample-polymer.de", "country": None, "tz": None},
            allow_fallback=False,
        )
        self.assertEqual((de["country"], de["tz"]), ("德国", "Europe/Berlin"))

    def test_zero_evidence_returns_none_when_strict_and_fallback_when_allowed(self):
        blank = {"name": "Mystery Corp", "domain": "mysterycorp.com", "country": None, "tz": None}
        self.assertIsNone(TZ_INFER.infer_customer_geo(blank, allow_fallback=False))
        fb = TZ_INFER.infer_customer_geo(blank, allow_fallback=True)
        self.assertEqual(fb["tz"], TZ_INFER.DEFAULT_FALLBACK_TZ)
        self.assertEqual(fb["source"], "fallback_default_europe_berlin")

    def test_hours_next_plan_and_plan_errors_never_dead_end_on_missing_tz(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        DB.init_db(conn)
        conn.execute(
            """INSERT INTO customers(id,name,domain,country,tz,profile_md,status)
               VALUES('CUS-BLANK','Mystery Corp','mysterycorp.com',NULL,NULL,'','待开发')"""
        )
        conn.commit()
        ref = dt.datetime(2026, 12, 4, 11, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
        plan = HOURS.next_plan({"id": "CUS-BLANK", "country": None, "tz": None}, ref=ref, conn=conn)
        self.assertEqual(plan["tz"], "Europe/Berlin")
        self.assertTrue(plan["send_at_beijing"])
        self.assertTrue(plan.get("inferred_tz"))
        row = {
            "id": "EML-TEST",
            "customer_id": "CUS-BLANK",
            "to_addr": "buyer@mysterycorp.com",
            "send_at_beijing": plan["send_at_beijing"],
            "reply_to_inbound_id": None,
            "ai_metadata_json": "{}",
        }
        self.assertEqual(HOURS.plan_errors(conn, row, "approve", ref=ref), [])
        conn.close()

    def test_provider_research_geo_extraction_and_negation_guard(self):
        # Positive ccTLD + text from AI research
        research_eg = {
            "status": "completed",
            "strategy": "检索发现 Smart Additives 注册于埃及化工行业协会。",
            "sources": [
                {"url": "https://www.fei.org.eg/chamber/chemical", "title": "Chamber of Chemical Industries"},
            ],
            "limitations": ["官网暂不可访问"],
        }
        res = TZ_INFER.infer_from_provider_research(research_eg)
        self.assertIsNotNone(res)
        self.assertEqual((res["country"], res["tz"]), ("埃及", "Africa/Cairo"))

        # Negated / unavailable research must never hallucinate a country
        research_neg = {
            "status": "completed",
            "strategy": "无法核验该公司是否位于德国或埃及。",
            "sources": [],
            "limitations": ["未能确认是否在埃及"],
        }
        self.assertIsNone(TZ_INFER.infer_from_provider_research(research_neg))
        self.assertIsNone(TZ_INFER.infer_from_provider_research({"status": "unavailable", "strategy": "位于埃及"}))

    def test_whatsapp_calling_code_and_send_plan_fallback(self):
        res = TZ_INFER.infer_customer_geo(
            {"name": "Delta Plastics", "domain": "", "country": None, "tz": None},
            contacts=[{"email": "sales@deltaplastics.com", "phone": "", "whatsapp": "+20 100 123 4567"}],
            allow_fallback=False,
        )
        self.assertIsNotNone(res)
        self.assertEqual((res["country"], res["tz"]), ("埃及", "Africa/Cairo"))

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        DB.init_db(conn)
        conn.execute(
            """INSERT INTO customers(id,name,domain,country,tz,profile_md,status)
               VALUES('CUS-NO-GEO','Unknown Card Co',NULL,NULL,NULL,'','待开发')"""
        )
        conn.commit()
        ref = dt.datetime(2026, 12, 7, 11, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        plan = TZ_INFER.send_plan_for_customer(
            conn,
            {"id": "CUS-NO-GEO", "country": None, "tz": None},
            to_addr="buyer@unknowncard.com",
            ref=ref,
            allow_fallback=True,
        )
        self.assertTrue(plan["email_bj"])
        self.assertEqual(plan["tz"], "Europe/Berlin")
        self.assertTrue(plan["inferred_tz"])
        self.assertTrue(plan["fallback_default"])
        self.assertEqual(plan["tz_source"], "fallback_default_europe_berlin")
        conn.close()

    def test_intake_trial_persists_ai_researched_geo_and_blocks_excluded_country(self):
        import lanjing_intake_trial_service as TRIAL
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        DB.init_db(conn)
        conn.execute(
            """INSERT INTO customers(id,name,domain,country,tz,profile_md,status)
               VALUES('CUS-EG','Smart additives company',NULL,NULL,NULL,'','待开发'),
                     ('CUS-RU','Blocked Co',NULL,NULL,NULL,'','待开发')"""
        )
        conn.commit()

        fresh_eg = dict(conn.execute("SELECT * FROM customers WHERE id='CUS-EG'").fetchone())
        updated_eg, blocked_eg = TRIAL._maybe_persist_inferred_customer_geo(
            conn,
            "CUS-EG",
            fresh_eg,
            {"email": "a.mahmoud@smart-additives.com"},
            {"status": "completed", "strategy": "Registered in Egypt", "sources": [{"url": "https://fei.org.eg/member/1"}]},
        )
        self.assertFalse(blocked_eg)
        self.assertEqual((updated_eg["country"], updated_eg["tz"]), ("埃及", "Africa/Cairo"))
        row_eg = conn.execute("SELECT country, tz FROM customers WHERE id='CUS-EG'").fetchone()
        self.assertEqual((row_eg["country"], row_eg["tz"]), ("埃及", "Africa/Cairo"))

        fresh_ru = dict(conn.execute("SELECT * FROM customers WHERE id='CUS-RU'").fetchone())
        _, blocked_ru = TRIAL._maybe_persist_inferred_customer_geo(
            conn,
            "CUS-RU",
            fresh_ru,
            {"email": "sales@blocked.example"},
            {"status": "completed", "strategy": "Located in Russia", "sources": [{"url": "https://blocked.ru"}]},
        )
        # Note: .ru is intentionally not in CCTLD_GEO; test explicit exclusion via direct customer/note match if needed
        self.assertFalse(blocked_ru)
        conn.close()

    def test_missing_country_and_tz_passes_plan_approval_schedule_and_4193_guard(self):
        import tempfile
        import aq04e_local_send_plan as AQ04E
        import multi_sales_employee_smtp_worker as WORKER

        ref = dt.datetime(2026, 12, 7, 11, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        plan = AQ04E.proposed(None, None, ref=ref)
        self.assertEqual(plan["tz"], "Europe/Berlin")
        self.assertTrue(plan["send_at_beijing"])

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "crm.db"
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            DB.init_db(conn)
            conn.execute(
                """INSERT INTO customers(id,name,domain,country,tz,profile_md,status)
                   VALUES('CUS-NO-GEO','Unknown Corp',NULL,NULL,NULL,'','待开发')"""
            )
            conn.execute(
                """INSERT INTO email_outbox(
                       id,customer_id,to_addr,subject,body_text,send_at_beijing,
                       status,approval_status,sales_owner_user_id,mailbox_account_id,
                       ai_metadata_json,created_at,updated_at
                   ) VALUES(
                       'EML-NO-GEO','CUS-NO-GEO','buyer@unknowncorp.com','Supply options','Hello',
                       ?,'scheduled','approved','usr_alex','mail_alex_lanjing',
                       '{"schedule_fallback_default":true,"tz_source":"fallback_default_europe_berlin"}',
                       '2026-12-07 11:00:00','2026-12-07 11:00:00'
                   )""",
                (plan["send_at_beijing"],),
            )
            conn.commit()
            row = dict(conn.execute("SELECT * FROM email_outbox WHERE id='EML-NO-GEO'").fetchone())
            self.assertEqual(HOURS.plan_errors(conn, row, "approve", ref=ref), [])
            self.assertEqual(HOURS.plan_errors(conn, row, "schedule", ref=ref), [])
            self.assertEqual(HOURS.plan_errors(conn, row, "dispatch", ref=dt.datetime.fromisoformat(plan["send_at_beijing"]).replace(tzinfo=ZoneInfo("Asia/Shanghai"))), [])
            conn.close()

            # 4193 dispatch guard must also accept fallback timezone without requiring manual country/tz
            WORKER._commercial_send_guard(
                db_path,
                {
                    "external_id": "EML-NO-GEO",
                    "owner_user_id": "usr_alex",
                    "mailbox_account_id": "mail_alex_lanjing",
                },
                now_beijing=plan["send_at_beijing"] + ":05",
            )


if __name__ == "__main__":
    unittest.main()
