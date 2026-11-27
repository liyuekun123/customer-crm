"""M6-98 employee onboarding read model: third-party channels mocked, no send."""
import unittest
from unittest.mock import patch

import sales_auth_context as AUTH
import multi_sales_employee_onboarding_m698 as ONBOARD
from test_multi_sales_original_edits_m632 import OriginalScopedEditTests, IRIS,SECRET


class EmployeeOnboardingTests(unittest.TestCase):
    def setUp(self):
        self.fixture=OriginalScopedEditTests(
            "test_original_email_signature_tab_is_private_and_revokes_only_own_draft")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.db=self.fixture.db
        self.conn=self.fixture.conn

    def read(self,*,inbound=False,whatsapp=False):
        return ONBOARD.inspect(self.conn,IRIS,database=self.db,
            email_connection={"bridge_reachable":inbound,
                "identity_verified":inbound,"outbound_approved":False},
            whatsapp_connection={"registered":True,
                "bridge_reachable":whatsapp,"identity_verified":whatsapp,
                "outbound_approved":False})

    def test_draft_ready_does_not_imply_inbound_mail_is_connected(self):
        result=self.read()
        self.assertTrue(result["ai_draft_prerequisites_ready"])
        stage=result["onboarding"]
        self.assertTrue(stage["ai_draft_technical_ready"])
        self.assertFalse(stage["inbound_readonly_connected"])
        self.assertFalse(stage["whatsapp_identity_connected"])
        self.assertTrue(stage["has_owned_customers"])
        self.assertFalse(stage["email_send_enabled"])
        self.assertFalse(stage["whatsapp_send_enabled"])
        self.assertFalse(stage["automatic_worker_triggered"])
        self.assertIn("inbound",stage["missing_required"])
        self.assertNotIn("direct_api",stage["missing_required"])
        self.assertNotIn("whatsapp",stage["missing_required"])

    def test_live_verified_own_mailbox_and_whatsapp_are_separate_states(self):
        result=self.read(inbound=True,whatsapp=True)
        stage=result["onboarding"]
        self.assertTrue(stage["inbound_readonly_connected"])
        self.assertTrue(stage["whatsapp_identity_connected"])
        self.assertFalse(stage["email_send_enabled"])
        self.assertFalse(stage["whatsapp_send_enabled"])
        self.assertFalse(stage["automatic_worker_triggered"])

    def test_no_signature_or_owned_customers_reflects_actual_blocker(self):
        self.conn.execute("DELETE FROM email_account_signatures WHERE account_id='mail_iris_mock'")
        self.conn.execute("UPDATE customers SET owner_user_id='usr_alex' WHERE id='CUS-IRIS'")
        self.conn.commit()
        result=self.read(inbound=True)
        stage=result["onboarding"]
        self.assertFalse(stage["ai_draft_technical_ready"])
        self.assertFalse(stage["has_owned_customers"])
        self.assertIn("signature",stage["missing_required"])
        self.assertIn("customers",stage["missing_required"])
        self.assertTrue(stage["inbound_readonly_connected"])

    def test_total_owned_differs_from_development_eligible_excluded_research(self):
        self.conn.execute("""INSERT INTO customers(id,name,owner_user_id,status,excluded)
            VALUES('CUS-M698-HELD','Fictional staged buyer',?,'待背调',1)""",(IRIS,))
        self.conn.commit()
        stage=self.read()["onboarding"]
        self.assertEqual(stage["ownership"],{
            "total":2,"development_eligible":1,
            "held_outside_development":1,"pending_background_check":1})
        self.assertTrue(stage["has_owned_customers"])
        self.assertIn("未进入 1 家",str(stage["steps"]))

    def test_agent_api_token_reports_only_own_direct_unrevoked_count(self):
        self.conn.execute("""INSERT INTO crm_integration_tokens
            (id,owner_user_id,label,token_hash,permission,created_at,expires_at)
            VALUES('mock_t0',?,'Fake direct','fake-secret-digest','direct',
                   '2026-11-02 11:00:00','2028-11-02 11:00:00')""",(IRIS,))
        self.conn.execute("""INSERT INTO crm_integration_tokens
            (id,owner_user_id,label,token_hash,permission,created_at,expires_at)
            VALUES('mock_t1','usr_alex','Another','alex-token-secret','direct',
                   '2026-11-02 11:00:00','2028-11-02 11:00:00')""")
        self.conn.commit()
        result=self.read()
        stage=result["onboarding"]
        self.assertTrue(stage["direct_api_token_configured"])
        self.assertNotIn("fake-secret-digest",str(result))
        self.assertNotIn("alex-token-secret",str(result))
        self.conn.execute("UPDATE crm_integration_tokens SET revoked_at='2026-11-02' WHERE id='mock_t0'")
        self.conn.commit()
        self.assertFalse(self.read()["onboarding"]["direct_api_token_configured"])

    def test_read_model_no_data_writes_or_approval(self):
        before=self.conn.total_changes
        data=self.read()
        self.assertEqual(self.conn.total_changes,before)
        self.assertEqual(data["my_outbox"].get("approved"),1)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM email_outbox WHERE id='EML-IRIS'").fetchone()[0],
            "approved")

    def test_signed_endpoint_includes_onboarding_without_wa_or_imap_network(self):
        path="/api/employee-workspace/ai-draft-readiness"
        headers=AUTH.make_headers("GET",path,b"",IRIS,SECRET)
        with patch.object(ONBOARD.CHANNELS,"mailbox_connection",
                          return_value={"bridge_reachable":False,
                                        "identity_verified":False,"outbound_approved":False}), \
             patch.object(ONBOARD.CHANNELS,"whatsapp_connection",
                          return_value={"registered":False,"bridge_reachable":False,
                                        "identity_verified":False,"outbound_approved":False}):
            before=self.conn.total_changes
            result=self.fixture.client.get(path,headers=headers)
            self.assertEqual(result.status_code,200,result.text)
            self.assertEqual(self.conn.total_changes,before)
            self.assertEqual(result.json()["onboarding"]["scope"],
                             "authenticated_employee_only")
        self.assertEqual(self.fixture.client.get(path).status_code,401)
        other=AUTH.make_headers("GET",path,b"","usr_alex",SECRET)
        self.assertEqual(self.fixture.client.get(path,headers=other).status_code,403)


if __name__=="__main__": unittest.main()
