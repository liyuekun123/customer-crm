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


if __name__ == "__main__":
    unittest.main()
