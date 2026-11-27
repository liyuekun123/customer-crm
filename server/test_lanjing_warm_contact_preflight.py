"""Historical warm-contact re-verification; no outbound send in this suite."""
import sqlite3
import unittest
from unittest.mock import patch

import crm_contact_research_service as RESEARCH
import lanjing_development_activation_service as ACT
import router_write


class WarmContactMXTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        self.c.executescript("""
        CREATE TABLE contacts(
           id TEXT PRIMARY KEY,customer_id TEXT,email TEXT,source TEXT,
           is_do_not_send INTEGER,verify_result TEXT,email_mx INTEGER,
           verified_at TEXT,verify_note TEXT);
        CREATE TABLE change_log(
           entity TEXT,entity_id TEXT,field TEXT,actor TEXT);
        INSERT INTO contacts(id,customer_id,email,source,is_do_not_send,
           verify_result,email_mx,verified_at,verify_note)
        VALUES('CON-M','CUS-M','buyer@examplebuyer.com',
               'Agent官网研究:https://examplebuyer.com/contact',
               1,'待核验',NULL,NULL,'Agent官网研究候选；自动核验通过前禁止外发');
        """)
        self.patchers=[
            patch.object(ACT.FIRST,"_facts",return_value=(
                {"id":"CUS-M","domain":"examplebuyer.com"},
                {"company":{"legacy_customer_id":"CUS-LEG"},"restrictions":[],
                 "historical_only":{},"contact_eligibility":"verify_new_company_contact_rights"})),
            patch.object(ACT.FIRST,"_restriction_errors",return_value=[]),
            patch.object(ACT.POOL,"_historical_research_allowed",return_value=True),
            patch("services.log_change"),
        ]
        for p in self.patchers:p.start()
        self.addCleanup(self.c.close)
        for p in self.patchers:self.addCleanup(p.stop)

    def contact(self):
        return dict(self.c.execute("SELECT * FROM contacts WHERE id='CON-M'").fetchone())

    def test_releases_only_official_technical_hold_after_positive_mx(self):
        with patch.object(router_write.EC,"check",return_value={
            "result":"通过","mx_status":"ok"}):
            r=ACT._verify_staged(self.c,"CON-M")
        self.assertTrue(r["ready"])
        self.assertEqual(self.contact()["verify_result"],"通过")
        self.assertEqual(self.contact()["is_do_not_send"],0)
        self.assertEqual(self.contact()["email_mx"],1)

    def test_no_mx_never_clears_holding_flag(self):
        with patch.object(router_write.EC,"check",return_value={
            "result":"无MX","mx_status":"none"}):
            r=ACT._verify_staged(self.c,"CON-M")
        self.assertFalse(r["ready"])
        self.assertEqual(self.contact()["is_do_not_send"],1)
        self.assertEqual(self.contact()["verify_result"],"无MX")

    def test_human_do_not_send_history_stops_before_dns(self):
        self.c.execute("INSERT INTO change_log VALUES('contacts','CON-M','is_do_not_send','user')")
        with patch.object(router_write.EC,"check") as check:
            r=ACT._verify_staged(self.c,"CON-M")
        self.assertFalse(r["ready"])
        self.assertEqual(r["blocked"],"human_opt_out_history")
        check.assert_not_called()
        self.assertEqual(self.contact()["is_do_not_send"],1)

    def test_unrelated_manual_block_never_released(self):
        self.c.execute("UPDATE contacts SET verify_note='do_not_contact'")
        with patch.object(router_write.EC,"check") as check:
            r=ACT._verify_staged(self.c,"CON-M")
        self.assertFalse(r["ready"])
        self.assertEqual(r["blocked"],"explicit_do_not_send")
        check.assert_not_called()

    def test_dns_transient_does_not_change_contact_or_authorize(self):
        with patch.object(router_write.EC,"check",return_value={
            "result":"待核验","mx_status":"error"}):
            r=ACT._verify_staged(self.c,"CON-M")
        self.assertFalse(r["ready"])
        self.assertEqual(r["blocked"],"mx_lookup_transient")
        self.assertEqual(self.contact()["verify_result"],"待核验")

    def test_historical_suppression_overrides_good_mx(self):
        with patch.object(ACT.POOL,"_historical_research_allowed",return_value=False):
            with patch.object(router_write.EC,"check") as check:
                r=ACT._verify_staged(self.c,"CON-M")
        self.assertFalse(r["ready"])
        check.assert_not_called()


if __name__=="__main__":
    unittest.main()
