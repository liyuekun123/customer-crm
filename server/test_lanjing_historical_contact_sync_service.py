"""Contact evidence safety and deterministic ranking regression."""
import unittest
import lanjing_historical_contact_sync_service as S

class HistoricalReplyParserTests(unittest.TestCase):
    def test_named_procurement_reply_before_quoted_mail(self):
        body=("Dear Alex\nBest regards\n\nClaudio Gallinella\n"
              "Purchasing department\nTEL +39 02 84245221\n"
              "MOB +39 3403259047\nEMAIL purchase@blaskem.com\n"
              "Da: alexli@luokechem.com\nSome quoted old mail")
        name,role,phone=S._signature(body,"Purchase")
        self.assertEqual(name,"Claudio Gallinella")
        self.assertEqual(role,"Purchasing department")
        self.assertTrue(phone.startswith("+39"))
    def test_customer_domain_is_mandatory(self):
        self.assertTrue(S._company_match("purchase@blaskem.com",{"domain":"blaskem.com"}))
        self.assertFalse(S._company_match("buyer@otherdomain.net",{"domain":"blaskem.com"}))
    def test_no_interest_and_quoted_role_guard(self):
        self.assertTrue(S._NO_FIT.search("we do not see an opportunity for collaboration"))
        name,role,_=S._signature("> raw material purchasing?\nGood regards","")
        self.assertEqual(role,"")
    def test_purchase_has_higher_rank_than_sales(self):
        base={"sender_matches_company":True,"email":"sales@blaskem.com",
              "name":"","role":"","date":"2026-10-07"}
        preferred={**base,"email":"purchase@blaskem.com","name":"Claudio Gallinella",
                   "role":"Purchasing department"}
        self.assertGreater(S._score(preferred),S._score(base))

if __name__=="__main__":unittest.main()
