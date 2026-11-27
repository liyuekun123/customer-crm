import unittest
import sqlite3
import db
import lanjing_contact_priority as S
import email_followup_service as FOLLOWUP

class ContactPriorityTests(unittest.TestCase):
    def test_named_procurement_and_related_beat_general_gateways(self):
        buyer={"email":"buyer@polymer.example","name":"A. Buyer","role":"Procurement"}
        technical={"email":"serap@polymer.example","name":"Serap","role":"Technical"}
        info={"email":"info@polymer.example","role":"general"}
        sales={"email":"sales@polymer.example","role":"sales"}
        self.assertEqual([x["email"] for x in sorted(
            (sales,info,technical,buyer),key=S.priority)],
            [buyer["email"],technical["email"],info["email"],sales["email"]])

    def test_sales_not_chosen_over_info_and_unrelated_hr_not_promoted(self):
        contacts=[
            {"email":"sales@polymer.example","role":"sales"},
            {"email":"info@polymer.example"},
            {"email":"staff@polymer.example","name":"Recruiter","role":"Human Resources"},
        ]
        self.assertEqual([x["email"] for x in sorted(contacts,key=S.priority)],
            ["info@polymer.example","sales@polymer.example","staff@polymer.example"])

    def test_a_personal_name_without_buyer_proof_is_not_procurement(self):
        lead={"email":"export@polymer.example","name":"Aykut Ayan","role":"Export Sales Manager"}
        self.assertGreater(S.priority(lead)[0],S.priority(
            {"email":"procurement@polymer.example","role":"Procurement"})[0])

    def test_stale_procurement_title_cannot_promote_shared_sales_mailbox(self):
        sales={"email":"sales@polymer.example","name":"Purchasing Manager","role":"Procurement"}
        info={"email":"info@polymer.example","role":"general"}
        self.assertGreater(S.priority(sales)[0],S.priority(info)[0])
        self.assertGreater(S.priority({"email":"export@polymer.example","role":"Purchasing"})[0],S.priority(info)[0])

    def test_product_sales_inquiry_purpose_overrules_mx_and_generic_name(self):
        sales={"email":"poinquiry@synthetic-resin.example",
               "role":"Sales","email_type":"general",
               "notes":"Official Contact Us: Product Sales Inquiries",
               "verify_result":"通过","email_mx":1,
               "verified_at":"2030-01-01"}
        card={"email":"enrique@synthetic-resin.example",
              "name":"Enrique Synthetic","role":"Technical Services Specialist",
              "verify_result":"待核验","email_mx":None}
        info={"email":"info@synthetic-resin.example","role":"General"}
        self.assertEqual(S.classification(sales),"sales_department")
        self.assertEqual([x["email"] for x in sorted((sales,card,info),key=S.priority)],
                         [card["email"],info["email"],sales["email"]])
        sales["email_mx"]=0
        sales["verify_result"]="无MX"
        self.assertEqual(S.priority(sales)[0],30)
        self.assertEqual(S.classification(
            {"email":"resin@synthetic-resin.example","role":"Sales",
             "email_type":"general",
             "notes":"Product Sales Inquiries"}),"sales_department")
        self.assertEqual(S.classification(
            {"email":"desk@synthetic-resin.example",
             "name":"Product Sales Team","role":"Sales",
             "email_type":"named",
             "notes":"Product Sales Inquiries"}),"sales_department")

    def test_procurement_stays_first_regardless_of_mx(self):
        buyer={"name":"Procurement Team","email":"procurement@synthetic.test",
               "role":"Procurement","email_type":"general","email_mx":None}
        sales={"email":"sales@synthetic.test","role":"Purchasing","email_mx":1,
               "is_primary":1,"verify_result":"通过"}
        self.assertLess(S.priority(buyer)[0],S.priority(sales)[0])

    def test_cold_sales_channel_ban_never_blocks_named_technical(self):
        for local in ("sales","export","poinquiry","salesinquiry",
                      "sales-info","sales_inquiry","marketing",
                      "sales-team","sales01","export-sales","sales.us"):
            desk={"email":local+"@synthetic.example","role":"Procurement",
                  "name":"Sales Department","verify_result":"通过",
                  "email_mx":1,"is_primary":1}
            self.assertFalse(S.cold_referral_eligible(desk),desk)
        self.assertFalse(S.cold_referral_eligible(
            {"email":"contact@synthetic.example",
             "role":"Product Sales Inquiries",
             "email_type":"general"}))
        self.assertTrue(S.cold_referral_eligible(
            {"email":"vincent@synthetic.example",
             "name":"Vincent Yockel","email_type":"named",
             "role":"Distribution Manager",
             "verify_result":"待核验","email_mx":None}))
        self.assertTrue(S.cold_referral_eligible(
            {"email":"procurement@synthetic.example",
             "role":"Procurement","email_type":"general"}))

    def test_actual_no_thread_selection_chooses_info_over_sales(self):
        conn=sqlite3.connect(":memory:")
        conn.row_factory=sqlite3.Row
        db.init_db(conn)
        try:
            conn.execute(
                """INSERT INTO customers(id,name,country) VALUES
                   ('CUS-SYN-P','Synthetic Polymer','Fictionland')""")
            for index,local in enumerate(("sales","info"),start=1):
                conn.execute(
                    """INSERT INTO contacts(id,customer_id,email,role,
                       verify_result,email_mx,verified_at,is_primary,is_fallback,
                       is_do_not_send)
                       VALUES(?,?,?,?,'通过',1,'2026-11-22',0,0,0)""",
                    (f"CON-SYN-{index}","CUS-SYN-P",
                     f"{local}@polymer.example",local))
            contact,reason=FOLLOWUP._pick_contact(
                conn,"CUS-SYN-P",preserve_sent_thread=False)
            self.assertIsNone(reason)
            self.assertEqual(contact["email"],"info@polymer.example")
        finally:
            conn.close()

if __name__=="__main__":
    unittest.main()
