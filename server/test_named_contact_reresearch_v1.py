"""Named-contact and source relevance tests; all fictional data/HTTP."""
import os
import unittest
from unittest.mock import patch
from fastapi import HTTPException
from test_multi_sales_original_edits_m632 import OriginalScopedEditTests,IRIS
import lanjing_manual_buyer_research as MANUAL
import lanjing_procurement_contact_research_service as BUYER
import lanjing_manual_info_followup as PARALLEL
import multi_sales_company_shared_read as READ
import multi_sales_original_api_compat as ORIGINAL
import queries


class NamedContactReresearchTests(unittest.TestCase):
    def setUp(self):
        env=patch.dict(os.environ,{
            "CRM_ACTIVE_COMPANY":"LANJING",
            "CRM_NATIVE_EMPLOYEE_ROUTING":"1",
            "CRM_4192_RETIRED":"1",
        })
        env.start();self.addCleanup(env.stop)
        self.fx=OriginalScopedEditTests(
            "test_pause_generic_followup_starts_buyer_research_without_draft_or_send")
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.conn=self.fx.conn
        self.fx._prepare_info_followup_research_fixture()
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,email,source,verify_result,
                 email_mx,verified_at,is_do_not_send)
               VALUES('CON-NAMED','CUS-IRIS','Named Person',
                 'Market Manager - Film & Packaging',
                 'named@fictional.example.test',
                 'Agent官网研究:https://fictional.example.test/team',
                 '通过',1,'2026-11-26 12:00:00',0)""")
        self.conn.commit()

    def test_contact_can_trigger_manual_research_independent_of_mail_stage(self):
        before=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-IRIS'").fetchone())
        accepted=MANUAL.request(
            self.conn,IRIS,"CUS-IRIS",contact_id="CON-NAMED")
        again=MANUAL.request(
            self.conn,IRIS,"CUS-IRIS",contact_id="CON-NAMED")
        self.conn.commit()
        self.assertTrue(accepted["changed"])
        self.assertFalse(again["changed"])
        self.assertFalse(accepted["provider_called"])
        self.assertEqual(before,dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-IRIS'").fetchone()))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM crm_manual_buyer_research_events"
        ).fetchone()[0],1)
        self.assertEqual(MANUAL.snapshot(
            self.conn,"CUS-IRIS")["contact_id"],"CON-NAMED")
        employee=READ.customer_detail(self.conn,IRIS,"CUS-IRIS")
        self.assertEqual(employee["relations"]["manual_buyer_research"]
                         ["requested_by"],IRIS)
        native=ORIGINAL.customer(self.conn,IRIS,"CUS-IRIS")
        self.assertEqual(native["customer"]["manual_buyer_research"]
                         ["contact_id"],"CON-NAMED")
        unrelated=READ.customer_detail(self.conn,"usr_alex","CUS-IRIS")
        self.assertIsNone(unrelated["relations"]["manual_buyer_research"])

    def test_cross_owner_or_unlinked_contact_cannot_start(self):
        MANUAL.ensure_schema(self.conn)
        with self.assertRaises(HTTPException):
            MANUAL.request(self.conn,"usr_alex","CUS-IRIS")
        with self.assertRaises(HTTPException):
            MANUAL.request(self.conn,IRIS,"CUS-IRIS",
                           contact_id="CON-DOES-NOT-EXIST")
        self.assertFalse(self.conn.execute(
            "SELECT 1 FROM crm_manual_buyer_research_events").fetchone())

    def test_queued_manual_research_prioritized_without_extra_ai(self):
        MANUAL.request(self.conn,IRIS,"CUS-IRIS",contact_id="CON-NAMED")
        candidate=BUYER._next_customer(self.conn,MANUAL.now_str())
        self.assertEqual(candidate["id"],"CUS-IRIS")
        self.assertFalse(self.conn.execute(
            "SELECT 1 FROM provider_call_audit").fetchone())

    def test_site_navigation_does_not_create_bogus_person(self):
        customer={"id":"CUS-IRIS","name":"Palmer Holland",
                  "domain":"palmerholland.com"}
        menu=("Palmer Holland Specialty Chemicals. Products & Markets "
              "Landscaping & Agriculture Healthcare & Pharma "
              "Food & Nutrition Medical & Pharmaceutical "
              "Care Medical Pharmaceutical Manufacturing "
              "Cosmetics & Personal Care Industrial & Manufacturing "
              "View All Markets Menu Close")
        self.assertTrue(BUYER._looks_like_navigation_not_person(
            "https://palmerholland.com/",menu,direct_email=False))
        self.assertFalse(BUYER._looks_like_navigation_not_person(
            "https://palmerholland.com/Teams-Territories/Jim-Norris",
            menu,direct_email=False))
        result={"findings":[{
            "name":"Care Medical Pharmaceutical",
            "role":"Manufacturing","email":None,
            "source_url":"https://palmerholland.com/",
            "excerpt":menu,"category":"first_party_or_known_source",
            "fetched":True}]}
        self.assertEqual(BUYER.persist(self.conn,customer,result)["created"],[])
        self.assertEqual(
            result["rejected_navigation_contacts"][0]["name"],
            "Care Medical Pharmaceutical")

    def test_jim_official_person_profile_is_not_rejected_as_menu(self):
        company={"name":"Palmer Holland","domain":"palmerholland.com"}
        url="https://www.palmerholland.com/Teams-Territories/Jim-Norris"
        body=("Palmer Holland - Teams & Territories. Jim Norris "
              "Market Manager - Film & Packaging. Jim's responsibilities "
              "include managing film and packaging strategy, supplier "
              "relationships and key accounts. Email Jim "
              "jnorris@palmerholland.com")
        lead=BUYER._independently_supported_ai_person(
            body,company,url,{"name":"Jim Norris",
             "job_title":"Market Manager - Film & Packaging",
             "email":"jnorris@palmerholland.com"})
        self.assertIsNotNone(lead)
        self.assertEqual(lead["name"],"Jim Norris")
        self.assertEqual(lead["email"],"jnorris@palmerholland.com")

if __name__=="__main__":unittest.main()
