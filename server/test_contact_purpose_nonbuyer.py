"""Synthetic regression: objective mailbox purpose, not technical delivery."""
import unittest
import sqlite3
from unittest.mock import Mock
import db
import lanjing_contact_priority as P
import lanjing_intake_trial_service as I
import sales_recipient_policy as S
import lanjing_qev_contact_recovery as Q
import ai_writing_first_touch_adapter as A
import ai_sales_draft_service as W

class PurposeTests(unittest.TestCase):
    def test_exact_evidence_binds_both_addresses_not_neighbor(self):
        source="Contact us For Investors Query Please Mail to: cs@example.test cs@example.test / investors@example.test investors@example.test SUBMIT info@example.test"
        for local in ("cs","investors"):
            c={"email":local+"@example.test","notes":source,"email_mx":1,"verify_result":"通过"}
            self.assertEqual(P.classification(c),"unsuitable")
            self.assertFalse(P.cold_referral_eligible(c))
        self.assertEqual(P.classification({"email":"info@example.test","notes":source}),"general_inquiry")
        self.assertEqual(P.classification({"email":"jane.finance@example.test","name":"Jane Finance","email_type":"named","role":"Procurement Manager"}),"named_procurement")
        self.assertEqual(P.classification({"email":"cs@example.test","notes":"Customer Service: cs@example.test"}),"uncategorized")
        self.assertTrue(P.cold_referral_eligible({"email":"owner@example.test","role":"Legal representative; public business hotline"}))
        self.assertTrue(P.cold_referral_eligible({"email":"jane@example.test","role":"Purchasing and Finance Manager"}))
    def test_rank_unknown_below_general_independent_of_verification(self):
        unknown={"email":"desk@example.test","email_mx":1,"verify_result":"通过"}
        general={"email":"info@example.test"}
        self.assertLess(P.priority(general),P.priority(unknown))
        self.assertLess(I._contact_commercial_route_rank(general),I._contact_commercial_route_rank(unknown))
        for local in ("investors","finance","hr","legal","careers","securities"):
            self.assertFalse(P.cold_referral_eligible({"email":local+"@example.test","role":"Procurement","email_mx":1}))
    def test_existing_pre_provider_guard_uses_literal_source(self):
        c=sqlite3.connect(":memory:");c.row_factory=sqlite3.Row
        self.addCleanup(c.close);db.init_db(c)
        c.execute("INSERT INTO customers(id,name,domain) VALUES('CUS-T','Synthetic','example.test')")
        c.execute("INSERT INTO contacts(id,customer_id,email,notes,email_mx,verify_result) VALUES('CON-T','CUS-T','cs@example.test','For Investors Query Please Mail to: cs@example.test / investors@example.test',1,'通过')")
        contact=dict(c.execute("SELECT * FROM contacts WHERE id='CON-T'").fetchone())
        self.assertTrue(S.sales_address(c,"CUS-T","cs@example.test"))
        self.assertTrue(S.errors(c,{"customer_id":"CUS-T","to_addr":"cs@example.test"}))
        self.assertFalse(S.errors(c,{"customer_id":"CUS-T","to_addr":"info@example.test"}))
        call=Mock(side_effect=AssertionError("must not call provider"))
        with self.assertRaisesRegex(W.WriterError,S.REASON):
            A.generate(c,{"id":"CUS-T"},contact,{},legacy_provider=call)
        call.assert_not_called()

    def test_qev_recovery_uses_same_business_purpose(self):
        c=sqlite3.connect(":memory:");c.row_factory=sqlite3.Row
        self.addCleanup(c.close);db.init_db(c)
        c.execute("INSERT INTO customers(id,name,domain) VALUES('CUS-T','Synthetic','example.test')")
        for idx,local in enumerate(("investors","cs","desk","info")):
            c.execute("INSERT INTO contacts(id,customer_id,email,source,notes,email_mx,verify_result) VALUES(?,?,?,?,?,1,'通过')",
                      ("CON-"+str(idx),"CUS-T",local+"@example.test","Agent官网研究:https://example.test/","For Investors Query Please Mail to: cs@example.test / investors@example.test"))
        import quickemailverification_service as V
        V.ensure_schema(c)
        rows=Q._candidate_rows(c,{"customer_id":"CUS-T","failed_email":"old@example.test"})
        self.assertEqual([r["email"] for r in rows],["info@example.test","desk@example.test"])
