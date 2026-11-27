"""Manual CRM country/region/IANA timezone, on synthetic isolated records."""
import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi import HTTPException
import db
import router_write as RW
import email_local_hours_policy as HOURS


class ManualLocationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=str(Path(self.tmp.name)/"location.sqlite")
        con=db.get_conn(self.path)
        db.init_db(con)
        con.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-MANUAL','Synthetic Test Client','已回复','now','now')""")
        con.commit()
        con.close()

    def update(self,fields):
        with patch.object(RW,"get_conn",side_effect=lambda:db.get_conn(self.path)):
            return RW.patch_customer_fields("CUS-MANUAL",RW.CustomerFieldsIn(
                fields=fields,reason="user manually sets local time"))

    def fetch(self):
        c=db.get_conn(self.path)
        try:
            return dict(c.execute("SELECT * FROM customers WHERE id='CUS-MANUAL'").fetchone())
        finally:
            c.close()

    def test_ufa_russia_manual_correction_enables_accurate_working_hours(self):
        result=self.update({"country":"Russia","region":"乌法（Ufa）",
                            "tz":"Asia/Yekaterinburg"})
        row=result["customer"]
        self.assertEqual(row["country"],"俄罗斯")
        self.assertEqual(row["region"],"乌法（Ufa）")
        self.assertEqual(row["tz"],"Asia/Yekaterinburg")
        plan=HOURS.next_plan(row,ref=dt.datetime(
            2026,10,30,19,35,tzinfo=ZoneInfo("Asia/Shanghai")))
        self.assertEqual(plan["tz"],"Asia/Yekaterinburg")
        self.assertEqual(plan["send_local"],"2026-11-02 09:00")
        self.assertEqual(plan["send_at_beijing"],"2026-11-02 12:00")
        c=db.get_conn(self.path)
        try:
            changes=[dict(r) for r in c.execute(
                "SELECT field,actor FROM change_log WHERE entity='customers' AND entity_id='CUS-MANUAL'")]
            self.assertTrue(any(x["field"]=="country" and x["actor"]=="web" for x in changes))
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        finally:c.close()

    def test_russia_requires_real_city_timezone_not_moscow_default(self):
        for val in ("俄罗斯","Russia","Russian Federation"):
            with self.subTest(country=val):
                with self.assertRaises(HTTPException) as ctx:
                    self.update({"country":val,"region":"Ufa","tz":""})
                self.assertEqual(ctx.exception.status_code,400)
        self.assertIsNone(self.fetch()["country"])

    def test_reject_invalid_zone_without_writing(self):
        with self.assertRaises(HTTPException) as ctx:
            self.update({"country":"俄罗斯","region":"乌法","tz":"Asia/NotARealCity"})
        self.assertEqual(ctx.exception.status_code,400)
        self.assertIsNone(self.fetch()["country"])

    def test_non_russian_country_can_use_country_default_or_explicit_zone(self):
        result=self.update({"country":"India","region":"Mumbai","tz":""})
        self.assertEqual(result["customer"]["country"],"印度")
        plan=HOURS.next_plan(result["customer"],ref=dt.datetime(
            2026,10,30,19,35,tzinfo=ZoneInfo("Asia/Shanghai")))
        self.assertEqual(plan["tz"],"Asia/Kolkata")
        # An old manual zone cannot silently carry over after country change.
        self.update({"country":"Russia","tz":"Asia/Yekaterinburg","region":"Ufa"})
        with self.assertRaises(HTTPException):
            self.update({"country":"俄罗斯","tz":""})
        # When changing away from Russia, reset old explicit zone.
        result=self.update({"country":"India"})
        self.assertIsNone(result["customer"]["tz"])


if __name__=="__main__":
    unittest.main()
