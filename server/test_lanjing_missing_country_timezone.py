"""Synthetic tests for safe country-to-IANA scheduling."""
import datetime
import unittest
from zoneinfo import ZoneInfo
import services
import agent_work_service as WORK

class LanjingCountryTimezoneFallback(unittest.TestCase):
    def test_supported_country_labels_have_explicit_iana_zones(self):
        for country,zone in [
           ("科威特","Asia/Kuwait"),
           ("巴勒斯坦","Asia/Hebron"),
           ("波兰/德国","Europe/Warsaw")
        ]:
            self.assertEqual(services.tz_for(country),zone)
            self.assertEqual(ZoneInfo(zone).key,zone)

    def test_polish_german_and_west_bank_gaza_offsets_match_near_term(self):
        for date in [datetime.datetime(2026,10,27,12),
                     datetime.datetime(2026,11,4,12),
                     datetime.datetime(2027,4,5,12)]:
            for left,right in [
                ("Europe/Warsaw","Europe/Berlin"),
                ("Asia/Hebron","Asia/Gaza")]:
                self.assertEqual(
                    date.replace(tzinfo=ZoneInfo(left)).utcoffset(),
                    date.replace(tzinfo=ZoneInfo(right)).utcoffset())

    def test_explicit_zone_wins_and_unknown_country_stays_blocked(self):
        self.assertEqual(
            services.tz_for("巴勒斯坦","Asia/Gaza"),"Asia/Gaza")
        self.assertIsNone(services.tz_for("Unconfirmed Country 99"))

    def test_email_review_schedule_stays_within_recipient_workday(self):
        for country in ("科威特","巴勒斯坦","波兰/德国"):
            result=WORK._safe_send_time(
                {"country":country,"tz":None},"email")
            self.assertTrue(result["send_at_beijing"],result)
            local=datetime.datetime.strptime(result["local"],"%Y-%m-%d %H:%M")
            self.assertLess(local.weekday(),5)
            self.assertGreaterEqual((local.hour,local.minute),(9,0))
            self.assertLessEqual((local.hour,local.minute),(16,0))

if __name__=="__main__":
    unittest.main()
