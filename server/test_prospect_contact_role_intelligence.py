"""No network and no customer data: explainable role/person separation."""
import unittest
import tempfile
import os
import datetime
import db

import prospect_contact_role_intelligence as I


class ContactRoleIntelligenceTests(unittest.TestCase):
    def test_exact_department_aliases_without_fuzzy_guessing(self):
        for email,role in {
            "procurement@fictional.example":"procurement",
            "purchase@fictional.example":"procurement",
            "supply_chain@fictional.example":"supply_chain",
            "technical@fictional.example":"technical",
            "research@fictional.example":"rd",
            "product@fictional.example":"product",
            "sales@fictional.example":"sales_referral",
        }.items():
            self.assertEqual(I.departmental_function(email),role)
        for email in ("john.procurement@fictional.example",
                      "technical-support@fictional.example",
                      "buyerjohn@fictional.example",
                      "quality@fictional.example","fake","purchase@domain"):
            self.assertIsNone(I.departmental_function(email))

    def test_department_role_is_not_named_buyer_or_purchase_proof(self):
        record={"email":"procurement@fictional.example","name":None,
                "role_type":"procurement","verification_status":"accepted",
                "source_type":"company_contact_page"}
        profile=I.role_evidence(record)
        self.assertEqual(profile["kind"],"department_function_mailbox")
        self.assertEqual(profile["department_function"],"procurement")
        self.assertFalse(profile["named_buyer_confirmed"])
        self.assertFalse(profile["purchase_proven"])

    def test_named_employee_is_distinguished_from_published_department(self):
        record={"email":"alice@fictional.example","name":"Alice Example",
                "role_type":"procurement","verification_status":"accepted",
                "source_type":"company_team_page"}
        p=I.role_evidence(record)
        self.assertEqual(p["kind"],"named_role_claim")
        self.assertFalse(p["named_buyer_confirmed"])
        self.assertFalse(p["purchase_proven"])
        record["source_type"]="public_directory"
        self.assertEqual(I.role_evidence(record)["kind"],"unverified_role")

    def test_summary_does_not_mutate_contacts_or_grant_outbound(self):
        contacts=[
            {"email":"purchasing@fictional.example","role_type":"procurement"},
            {"email":"hello@fictional.example","is_gateway":True},
            {"email":"guessed@fictional.example","role_type":"unknown"},
        ]
        before=repr(contacts)
        result=I.summary(contacts)
        self.assertEqual(repr(contacts),before)
        self.assertEqual(result["department_function_mailboxes"],1)
        self.assertEqual(result["referral_gateways"],1)
        self.assertEqual(result["unverified_roles"],1)
        self.assertTrue(result["department_mailbox_not_named_buyer"])
        self.assertTrue(result["no_outbound_authority"])

    def test_named_employee_requires_exact_original_page_co_location(self):
        with tempfile.TemporaryDirectory() as folder:
            conn=db.get_conn(os.path.join(folder,"role.db"))
            try:
                db.init_db(conn)
                stamp=db.now_str()
                conn.execute(
                    """INSERT INTO prospect_candidates(id,company_name,domain,website,
                       discovery_status,created_at,updated_at)
                       VALUES('PRO-MOCK','Mock Polymer','fictional.example',
                       'https://fictional.example','discovered',?,?)""",(stamp,stamp),
                )
                candidate=dict(conn.execute(
                    "SELECT * FROM prospect_candidates WHERE id='PRO-MOCK'"
                ).fetchone())
                contact={
                    "name":"Alice Example","job_title":"Procurement Manager",
                    "email":"alice@fictional.example",
                    "source_type":"company_team_page",
                    "source_url":"https://fictional.example/team",
                    "verification_status":"accepted",
                    "role_type":"procurement",
                }
                self.assertIsNone(I.named_buyer_page_proof(conn,candidate,contact))
                conn.execute(
                    """INSERT INTO prospect_evidence(id,candidate_id,evidence_type,
                       source_url,raw_text,created_at)
                       VALUES('E-MOCK','PRO-MOCK','website_page',
                       'https://fictional.example/team',?,?)""",
                    ("Alice Example, Procurement Manager, "
                     "alice@fictional.example handles supplier onboarding.",stamp),
                )
                conn.commit()
                result=I.named_buyer_page_proof(conn,candidate,contact)
                self.assertEqual(result["kind"],"named_official_buyer_role")
                self.assertFalse(result["purchase_proven"])
                conn.execute(
                    "UPDATE prospect_evidence SET raw_text=? WHERE id='E-MOCK'",
                    ("Alice Example, Procurement Manager, "
                     "bob@fictional.example, alice@fictional.example",),
                )
                conn.commit()
                self.assertIsNone(I.named_buyer_page_proof(conn,candidate,contact))
            finally:
                conn.close()


if __name__=="__main__":
    unittest.main()
