"""M720: shared company funnel + equal human review, personal ownership.

Every record is fictitious and every write targets temporary SQLite.
No external prospect lookup, mail, actual promotion or real CRM mutation.
"""
import unittest
from unittest.mock import patch

import multi_sales_shared_prospect_pipeline_m720 as PIPE
import test_multi_sales_original_ui_contract as UI


class SharedProspectPipelineTests(unittest.TestCase):
    def setUp(self):
        fake=UI.OriginalUIContractTests(
            "test_canonical_alex_html_and_javascript_bytes_not_copied")
        fake.setUp()
        self.addCleanup(fake.doCleanups)
        self.fake=fake
        self.db=fake.conn
        self.db.executemany(
            """INSERT INTO prospect_candidates(
              id,company_name,domain,country,discovery_status,
              buyer_fit,country_validation_status,crm_customer_id,
              created_at,updated_at)
              VALUES(?,?,?,'Testland',?,'target_buyer','confirmed',?,
                     '2026-11-04 10:00:00','2026-11-04 10:00:00')""",
            [
              ("PRO-M720-ALEX","Company Owned by Alex","alex-prospect.example.test",
               "promoted_to_crm","CUS-FAKE"),
              ("PRO-M720-IRIS","Company Owned by Iris","iris-prospect.example.test",
               "promoted_to_crm","CUS-IRIS"),
              ("PRO-M720-READY","Fictional Shared Prospect","public-prospect.example.test",
               "discovered",None),
            ])
        self.db.execute(
            """UPDATE customers SET source_primary='Prospect Discovery',
               source_ref='PRO-M720-ALEX' WHERE id='CUS-FAKE'""")
        self.db.execute(
            """UPDATE customers SET source_primary='Prospect Discovery',
               source_ref='PRO-M720-IRIS' WHERE id='CUS-IRIS'""")
        self.db.commit()

    def test_iris_gets_same_aggregate_funnel_with_only_her_promoted_customers(self):
        iris=self.fake.get("/api/daily-acquisition/workbench")
        alex=self.fake.get("/api/daily-acquisition/workbench",uid="usr_alex")
        self.assertEqual(iris.status_code,200,iris.text[:1000])
        self.assertEqual(alex.status_code,200,alex.text[:1000])
        a,b=iris.json(),alex.json()
        self.assertEqual(a["headline"],b["headline"])
        self.assertEqual(a["headline"]["discoveries_total"],3)
        self.assertEqual(a["headline"]["promoted_to_crm"],2)
        self.assertEqual(a["scope"],"company_shared_prospect_pipeline")
        self.assertEqual(a["aggregate_metrics_scope"],
                         "company_not_personal_performance")
        self.assertFalse(a["can_trigger_discovery"])
        self.assertFalse(a["can_auto_approve_or_send"])
        self.assertEqual([x["customer_id"] for x in
                          a["discovery_outreach"]["customers"]],["CUS-IRIS"])
        self.assertEqual([x["customer_id"] for x in
                          b["discovery_outreach"]["customers"]],["CUS-FAKE"])
        self.assertNotIn("Company Owned by Alex",
                         str(a["discovery_outreach"]["customers"]))
        self.assertNotIn("Company Owned by Iris",
                         str(b["discovery_outreach"]["customers"]))
        self.assertEqual(self.fake.client.get(
            "/api/daily-acquisition/workbench").status_code,401)
        self.assertIn('api("/api/daily-acquisition/report-snapshots?kind=qualification")',
                      self.fake.get("/app.js").text)

    def test_today_results_are_persisted_only_and_account_scoped(self):
        self.db.execute("""INSERT INTO email_outbox(id,customer_id,status,approval_status,
            sales_owner_user_id,mailbox_account_id) VALUES
            ('EML-TODAY-OWN','CUS-FAKE','awaiting_approval','awaiting_approval','usr_alex',NULL),
            ('EML-TODAY-FOREIGN','CUS-IRIS','sent','approved','usr_alex',NULL)""")
        self.db.commit()
        url="/api/daily-acquisition/today-results"
        with patch.object(PIPE.FUNNEL,"report",side_effect=AssertionError("full report forbidden")):
            iris=self.fake.get(url)
            alex=self.fake.get(url,uid="usr_alex")
        self.assertEqual(iris.status_code,200,iris.text)
        self.assertEqual(alex.status_code,200,alex.text)
        a,b=iris.json(),alex.json()
        self.assertEqual(a["headline"],b["headline"])
        self.assertEqual(a["headline"]["discoveries_total"],3)
        self.assertEqual(a["headline"]["promoted_to_crm"],2)
        self.assertEqual(a["own_promoted"]["customers"],1)
        self.assertEqual(b["own_promoted"]["customers"],1)
        self.assertEqual(a["own_promoted"]["sent"],0)
        self.assertEqual(a["own_promoted"]["waiting_approval"],0)
        self.assertEqual(b["own_promoted"]["waiting_approval"],1)
        self.assertEqual(b["own_promoted"]["sent"],0)
        self.assertNotIn("conversion_priorities",a)
        self.assertNotIn("autonomous_acquisition_audit",a)
        self.assertEqual(self.fake.client.get(url).status_code,401)

    def test_shared_commercial_review_is_readable_and_recorded_by_actual_iris(self):
        p="/api/daily-acquisition/commercial-review"
        board=self.fake.get(p)
        self.assertEqual(board.status_code,200,board.text[:1000])
        self.assertEqual(board.json()["scope"],"company_shared_candidate_evidence")
        self.assertIn("ai_summary",board.json())
        detail=self.fake.get(p+"/PRO-M720-READY")
        self.assertEqual(detail.status_code,200,detail.text[:1000])
        self.assertFalse(detail.json()["category_review_ready"])
        payload={
            "decision":"needs_official_contact",
            "review_hash":detail.json()["review_hash"],
            "note":"需取得虚构公司的官网联系渠道证据后再审核。",
        }
        created=self.fake.send(p+"/PRO-M720-READY",payload)
        self.assertEqual(created.status_code,200,created.text[:1000])
        self.assertTrue(created.json()["created"])
        self.assertFalse(created.json()["promoted"])
        self.assertFalse(created.json()["email_sent"])
        repeat=self.fake.send(p+"/PRO-M720-READY",payload)
        self.assertEqual(repeat.status_code,200,repeat.text[:1000])
        self.assertFalse(repeat.json()["created"])
        audit=self.db.execute(
            """SELECT actor FROM change_log WHERE entity='prospect_candidates'
               AND entity_id='PRO-M720-READY' AND field='commercial_review'
               ORDER BY id DESC LIMIT 1""").fetchone()
        self.assertEqual(audit["actor"],"usr_fake_iris")
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM customers").fetchone()[0],2)

    def test_prospect_workbench_details_shared_but_other_customer_link_redacted(self):
        path=("/api/prospects?compact=1&summary_only=0&limit=3"
              "&ids=PRO-M720-ALEX,PRO-M720-IRIS,PRO-M720-READY")
        iris=self.fake.get(path)
        self.assertEqual(iris.status_code,200,iris.text[:1000])
        rows={x["id"]:x for x in iris.json()["items"]}
        self.assertEqual(rows["PRO-M720-READY"]["company_name"],
                         "Fictional Shared Prospect")
        self.assertIn("matches",rows["PRO-M720-READY"])
        self.assertIn("evidence_profile",rows["PRO-M720-READY"])
        self.assertIn("contact_summary",rows["PRO-M720-READY"])
        self.assertEqual(rows["PRO-M720-IRIS"]["crm_customer_id"],"CUS-IRIS")
        self.assertIsNone(rows["PRO-M720-ALEX"]["crm_customer_id"])
        self.assertTrue(rows["PRO-M720-ALEX"]["promoted_customer_owned_by_other"])
        alex=self.fake.get(path,uid="usr_alex")
        self.assertEqual(alex.status_code,200,alex.text[:1000])
        other={x["id"]:x for x in alex.json()["items"]}
        self.assertIsNone(other["PRO-M720-IRIS"]["crm_customer_id"])
        self.assertEqual(other["PRO-M720-ALEX"]["crm_customer_id"],"CUS-FAKE")
        self.assertEqual(self.fake.client.get(path).status_code,401)

    def test_m721_existing_candidate_never_self_matches_or_displays_placeholder(self):
        path="/api/prospects?compact=1&limit=3&ids=PRO-M720-READY"
        response=self.fake.get(path)
        self.assertEqual(response.status_code,200,response.text[:1000])
        result=response.json()["items"][0]
        self.assertEqual(result["duplicate"]["status"],"new")
        self.assertEqual(result["duplicate"]["check_scope"],
                         "local_exact_readonly")
        self.assertIsNone(result["duplicate"]["prospect_id"])
        self.assertIsNone(result["duplicate"]["crm_customer_id"])
        self.assertNotIn("unverified_readonly_check",response.text)
        script=self.fake.get("/app.js").text
        self.assertIn("发现另一条可能重复的潜客",script)
        self.assertNotIn("esc(dup.status)",script)

    def test_m721_real_other_prospect_match_uses_shared_prospect_id(self):
        self.db.execute(
            """INSERT INTO prospect_candidates(
               id,company_name,domain,normalized_name,discovery_status)
               VALUES('PRO-M721-OTHER','Fictional Separate Entity',
                      'public-prospect.example.test','fictional separate entity',
                      'discovered')""")
        self.db.commit()
        path="/api/prospects?compact=1&ids=PRO-M720-READY"
        duplicate=self.fake.get(path).json()["items"][0]["duplicate"]
        self.assertEqual(duplicate["status"],"possible_duplicate")
        self.assertEqual(duplicate["prospect_id"],"PRO-M721-OTHER")
        self.assertIsNone(duplicate["crm_customer_id"])

    def test_m721_crm_match_never_discloses_another_employees_customer_id(self):
        # The CRM already contains a company with this domain, owned by Alex.
        # Its existence may be flagged to prevent duplicate creation, but its
        # ID and any private mail data are NOT a shared prospect entitlement.
        self.db.execute(
            "UPDATE customers SET domain=? WHERE id='CUS-FAKE'",
            ("public-prospect.example.test",))
        self.db.commit()
        path="/api/prospects?compact=1&ids=PRO-M720-READY"
        iris=self.fake.get(path).json()["items"][0]["duplicate"]
        alex=self.fake.get(path,uid="usr_alex").json()["items"][0]["duplicate"]
        self.assertEqual(iris["status"],"existing_crm_customer")
        self.assertIsNone(iris["crm_customer_id"])
        self.assertEqual(alex["status"],"existing_crm_customer")
        self.assertEqual(alex["crm_customer_id"],"CUS-FAKE")
        self.assertEqual(iris["check_scope"],"local_exact_readonly")

    def test_discovery_run_readonly_endpoint_available_for_both_employees(self):
        endpoint="/api/discovery/runs?limit=1"
        for uid in ("usr_fake_iris","usr_alex"):
            response=self.fake.get(endpoint,uid=uid)
            self.assertEqual(response.status_code,200,response.text[:1000])
            self.assertEqual(response.json()["scope"],
                             "company_shared_discovery_run_status")
            self.assertEqual(response.json()["items"],[])
            self.assertTrue(response.json()["no_new_discovery_triggered"])
        self.assertEqual(self.fake.client.get(endpoint).status_code,401)

    def test_unverified_candidate_cannot_be_promoted_or_sent(self):
        candidate="PRO-M720-READY"
        path="/api/prospects/"+candidate+"/add-to-customer-pool"
        denial=self.fake.send(path,{})
        self.assertEqual(denial.status_code,409,denial.text[:1000])
        self.assertEqual(self.db.execute(
            "SELECT discovery_status FROM prospect_candidates WHERE id=?",
            (candidate,)).fetchone()[0],"discovered")
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.fake.get(
            "/api/prospects/PRO-NOT-EXIST/category-promotion-preflight").status_code,404)
        self.assertEqual(self.fake.client.post(path,json={}).status_code,401)

    def test_click_to_promote_uses_signed_employee_not_admin_default(self):
        candidate="PRO-M720-READY"
        path="/api/prospects/"+candidate+"/add-to-customer-pool"
        def synthetic_promotion(conn,can_id,*,actor,actor_user_id,**kw):
            self.assertEqual(actor,"human_category_review")
            self.assertEqual(actor_user_id,"usr_fake_iris")
            self.assertEqual(can_id,candidate)
            self.assertTrue(kw["category_review_hash"])
            conn.execute(
                """INSERT INTO customers(id,name,owner_user_id,source_primary,source_ref)
                   VALUES('CUS-M720-NEW','Fictional New Customer',?,
                          'Prospect Discovery',?)""",(actor_user_id,can_id))
            conn.execute(
                """UPDATE prospect_candidates
                   SET discovery_status='promoted_to_crm',
                       crm_customer_id='CUS-M720-NEW' WHERE id=?""",(can_id,))
            return {"ok":True,"created":True,"customer_id":"CUS-M720-NEW"}
        with patch.object(PIPE.PPS,"category_promotion_preflight",
                          return_value={"eligible":True,"reasons":[],
                                        "review_hash":"synthetic-read-only-hash"}),patch.object(
                PIPE.PPS,"promote_candidate",side_effect=synthetic_promotion) as promote:
            response=self.fake.send(path,{})
        self.assertEqual(response.status_code,200,response.text[:1000])
        self.assertTrue(response.json()["created"])
        self.assertFalse(response.json()["outbound_authorized"])
        self.assertFalse(response.json()["sent"])
        promote.assert_called_once()
        owner=self.db.execute(
            "SELECT owner_user_id FROM customers WHERE id='CUS-M720-NEW'"
        ).fetchone()[0]
        self.assertEqual(owner,"usr_fake_iris")
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        # Another staff member must not claim the same already-promoted lead.
        forbidden=self.fake.send(path,{},uid="usr_alex")
        self.assertEqual(forbidden.status_code,409,forbidden.text[:1000])
        own_repeat=self.fake.send(path,{})
        self.assertEqual(own_repeat.status_code,200,own_repeat.text[:1000])
        self.assertTrue(own_repeat.json()["already_in_pool"])


if __name__=="__main__":
    unittest.main()
