"""Synthetic, per-email, audited sales-country decision; no real sending."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import email_country_policy_exception as EX
import lanjing_country_only_policy as COUNTRY
import lanjing_initial_outreach_service as INITIAL
import email_outbox_service as EOS


class CountryPreferenceConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn=db.get_conn(str(Path(self.tmp.name)/"synthetic.db"))
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.customer={
            "id":"CUS-SYNTHETIC","country":"俄罗斯",
            "excluded":0,"merged_into":None,
            "status":"待开发","exclude_reason":None,
        }
        self.row={
            "id":"EML-SYNTHETIC","customer_id":"CUS-SYNTHETIC",
            "content_hash":"mock-hash-1",
        }
        self.conn.execute(
            """INSERT INTO customers(id,name,status,country,created_at,updated_at)
               VALUES('CUS-SYNTHETIC','Synthetic Buyer','待开发','俄罗斯','now','now')"""
        )
        self.conn.commit()

    def test_soft_country_policy_does_not_hide_other_restrictions(self):
        empty={"restrictions":[],"historical_only":{}}
        self.assertEqual(
            INITIAL._restriction_errors(self.customer,empty),
            ["客户国家在排除范围"])
        self.assertEqual(
            INITIAL._restriction_errors(self.customer,empty,country_exception=True),
            [])
        self.assertEqual(
            INITIAL._restriction_errors(
                self.customer,{**empty,"restrictions":[{
                    "severity":"hard_block","channel":"all",
                    "evidence_ref":"explicit opt-out"}]},
                country_exception=True),
            ["历史收件人限制：explicit opt-out"])
        for blocked in (
            {**self.customer,"status":"不再开发"},
            {**self.customer,"merged_into":"CUS-OTHER"},
            {**self.customer,"excluded":1,"exclude_reason":"客户明确要求退订"},
        ):
            self.assertFalse(EX.eligibility(blocked))
            errs=INITIAL._restriction_errors(
                blocked,empty,country_exception=True)
            self.assertIn("客户已暂停、排除或合并",errs)

    def test_country_only_marked_excluded_is_confirmable_not_hard_stop(self):
        self.customer.update(excluded=1,
                             exclude_reason=COUNTRY.EXCLUDED_COUNTRY_REASON)
        self.assertTrue(EX.eligibility(self.customer))
        self.assertEqual(
            INITIAL._restriction_errors(
                self.customer,{"restrictions":[],"historical_only":{}},
                country_exception=True),
            [])

    def test_confirmation_is_specific_to_mail_version_country_and_sender(self):
        self.assertFalse(EX.valid(self.conn,self.row,self.customer))
        EX.record(self.conn,self.row,self.customer,actor="owner-1")
        self.assertTrue(EX.valid(self.conn,self.row,self.customer))
        self.assertFalse(EX.valid(
            self.conn,{**self.row,"content_hash":"new-content"},self.customer))
        self.assertFalse(EX.valid(
            self.conn,{**self.row,"id":"EML-ANOTHER"},self.customer))
        self.assertFalse(EX.valid(
            self.conn,self.row,{**self.customer,"country":"伊朗"}))
        self.assertFalse(EX.valid(
            self.conn,self.row,{**self.customer,"excluded":1,
                               "exclude_reason":"永久退信"}))
        self.assertEqual(self.conn.execute(
            "SELECT approved_by,content_hash FROM email_country_policy_exceptions "
            "WHERE email_id='EML-SYNTHETIC'").fetchone()[:],
            ("owner-1","mock-hash-1"))

    def test_india_needs_no_country_exception_and_cannot_fake_one(self):
        india={**self.customer,"country":"印度"}
        self.assertFalse(COUNTRY.country_blocked(india["country"]))
        self.assertFalse(EX.eligibility(india))
        self.assertNotIn("客户国家在排除范围",
            INITIAL._restriction_errors(india,{"restrictions":[],
                                               "historical_only":{}}))
        with self.assertRaises(ValueError):
            EX.record(self.conn,self.row,india,actor="owner-1")
        self.assertFalse(EX.valid(self.conn,self.row,india))

    def test_unconfirmed_auto_approval_never_creates_exception(self):
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE name="
            "'email_country_policy_exceptions'").fetchone()[0],0)
        self.assertFalse(EX.valid(self.conn,self.row,self.customer))

    def test_dispatch_exclusion_not_bypassed_until_matching_human_confirmation(self):
        self.conn.execute(
            "UPDATE customers SET excluded=1,exclude_reason=? WHERE id='CUS-SYNTHETIC'",
            (COUNTRY.EXCLUDED_COUNTRY_REASON,))
        self.customer.update(excluded=1,
                             exclude_reason=COUNTRY.EXCLUDED_COUNTRY_REASON)
        draft={**self.row,"status":"approved","approval_status":"approved",
               "approved_content_hash":"mock-hash-1",
               "to_addr":"buyer@example.invalid","cc":None,
               "body_text":"A synthetic email","body_html":"<div>Test</div>",
               "subject":"Synthetic quote","task_id":None,
               "contact_id":None,"attachments_json":"[]",
               "send_at_beijing":None,"in_reply_to":None,"references_json":"[]"}
        with (
            patch.object(EOS.LBC,"PUBLIC_BRAND","luoke"),
            patch.object(EOS,"mandatory_ai_source_errors",return_value=[]),
            patch.object(EOS,"task_purpose_errors",return_value=[]),
            patch.object(EOS,"company_parallel_first_touch_errors",return_value=[]),
            patch.object(EOS,"outbound_closing_errors",return_value=[]),
            patch.object(EOS,"has_unresolved_quote_price",return_value=False),
            patch.object(EOS,"successful_sibling_dispatch",return_value=None),
            patch.object(EOS,"approval_valid",return_value=True),
        ):
            before=EOS.pre_send_errors(self.conn,draft,"send_now")
            self.assertIn("客户已被排除，禁止发送",before)
            EX.record(self.conn,draft,self.customer,actor="owner-1")
            after=EOS.pre_send_errors(self.conn,draft,"send_now")
            self.assertNotIn("客户已被排除，禁止发送",after)
            changed={**draft,"content_hash":"different-mail-version",
                     "approved_content_hash":"different-mail-version"}
            new_version=EOS.pre_send_errors(self.conn,changed,"send_now")
            self.assertIn("客户已被排除，禁止发送",new_version)

    def test_human_approval_does_not_require_country_confirmation(self):
        draft={**self.row,"to_addr":"buyer@example.invalid","subject":"Synthetic inquiry","body_text":"Synthetic copy"}
        history={"restrictions":[],"historical_only":{}}
        with patch.object(INITIAL.LBC,"PUBLIC_BRAND","lanjing"), patch.object(INITIAL,"_facts",return_value=(self.customer,history)), patch.object(INITIAL,"_has_touch",return_value=True), patch.object(INITIAL,"_contact_errors",return_value=[]):
            result=INITIAL.approval_errors(self.conn,draft)
            self.assertNotIn("客户国家在排除范围",result)
            self.customer.update(excluded=1,exclude_reason=COUNTRY.EXCLUDED_COUNTRY_REASON)
            result=INITIAL.approval_errors(self.conn,draft)
            self.assertNotIn("客户已暂停、排除或合并",result)
            self.customer.update(exclude_reason="客户明确禁止联系")
            self.assertIn("客户已暂停、排除或合并",INITIAL.approval_errors(self.conn,draft))

    def test_explicit_opt_out_is_still_hard_block_even_after_country_confirmation(self):
        EX.record(self.conn,self.row,self.customer,actor="owner-1")
        self.conn.execute(
            "UPDATE customers SET excluded=1,exclude_reason='客户明确禁止联系' "
            "WHERE id='CUS-SYNTHETIC'")
        self.assertFalse(EX.valid(self.conn,self.row))
        self.assertFalse(EX.eligibility({
            **self.customer,"excluded":1,
            "exclude_reason":"客户明确禁止联系"}))


if __name__=="__main__":
    unittest.main()
