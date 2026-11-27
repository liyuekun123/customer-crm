"""M6-92 employee Agent API, including submit-only and direct-create permissions.

All records and credentials are fictional and live only in a temporary SQLite DB.
"""
from __future__ import annotations
import hashlib
import json
import os
import unittest
from unittest.mock import patch

import db
import customer_intake as INTAKE
import sales_auth_context as AUTH
from test_multi_sales_native_backend_m640 import SECRET
from test_multi_sales_native_gateway_e2e_m640 import NativeEndToEndTests


class EmployeeCustomerIntakeApiTests(NativeEndToEndTests):
    def setUp(self):
        self.feature_env=patch.dict(os.environ,{
            "CRM_EMPLOYEE_INTAKE_TOKEN_ISSUE_ENABLED":"0",
            "CRM_EMPLOYEE_INTAKE_TOKEN_REVOKE_ENABLED":"0",
            "CRM_EMPLOYEE_EXTERNAL_INTAKE_ENABLED":"0",
        })
        self.feature_env.start()
        self.addCleanup(self.feature_env.stop)
        super().setUp()
        self.fake_db=str(self.fixture.path)
        INTAKE.ensure_schema(self.fixture.conn)
        self.fixture.conn.commit()
        self.conn_patch=patch.object(INTAKE,"get_conn",
                                     lambda:db.get_conn(self.fake_db))
        self.scope_patch=patch.object(INTAKE.SCOPE,"selected_db",
                                      lambda:self.fake_db)
        self.secret_patch=patch.object(AUTH,"shared_secret",lambda:SECRET)
        for p in (self.conn_patch,self.scope_patch,self.secret_patch):
            p.start()
            self.addCleanup(p.stop)

    def sign_in_iris(self):
        response=self.login(self.iris,"iris@lanjingchemical.com","fictional-iris")
        self.assertEqual(response.status_code,303,response.text)

    def test_iris_can_issue_own_submit_token_and_post_through_4181_to_4180(self):
        self.sign_in_iris()
        overview=self.iris.get("/api/intake/overview")
        self.assertEqual(overview.status_code,200,overview.text)
        self.assertTrue(overview.json()["can_issue_token"])
        self.assertTrue(overview.json()["can_issue_direct_token"])
        self.assertTrue(overview.json()["can_revoke_token"])

        issued=self.iris.post("/api/intake/tokens",json={
            "label":"Iris Synthetic Agent","permission":"submit"})
        self.assertEqual(issued.status_code,200,issued.text)
        credential=issued.json()["token"]
        self.assertTrue(credential.startswith("ljint_"))
        token_id=issued.json()["id"]
        saved=self.fixture.conn.execute(
            "SELECT owner_user_id,permission,token_hash,daily_limit FROM crm_integration_tokens WHERE id=?",
            (token_id,)).fetchone()
        self.assertEqual(saved["owner_user_id"],"usr_fake_iris")
        self.assertEqual(saved["permission"],"submit")
        self.assertEqual(saved["daily_limit"],0)
        self.assertEqual(saved["token_hash"],hashlib.sha256(credential.encode()).hexdigest())
        self.assertNotEqual(saved["token_hash"],credential)

        payload={"company_name":"Fictional Iris API Buyer",
            "website":"https://fictional-iris-buyer.example","country":"India",
            "notes":"Synthetic end-to-end test only",
            "products":["AO-1010"],"evidence_urls":[],
            "idempotency_key":"m692-fictional-iris-buyer-001"}
        self.upstream_ports.clear()
        # Hostile browser identity headers are stripped and replaced by 4181;
        # the Bearer token, not caller-supplied user IDs, chooses Iris.
        headers={"Authorization":"Bearer "+credential,
                 "X-CRM-Signed-User":"usr_alex",
                 "X-CRM-Integration-Token-Id":"tok_00000000000000000000"}
        response=self.unauthorized.post("/api/v1/integrations/customers",
                                         headers=headers,json=payload)
        self.assertEqual(response.status_code,200,response.text)
        first=response.json()
        self.assertTrue(first["created"])
        self.assertEqual(first["status"],"pending")
        self.assertIsNone(first["customer_id"])
        self.assertEqual(self.upstream_ports,[4180])

        row=self.fixture.conn.execute(
            "SELECT owner_user_id,source,status,customer_id FROM crm_customer_intake WHERE id=?",
            (first["submission_id"],)).fetchone()
        self.assertEqual(tuple(row),("usr_fake_iris","external_agent","pending",None))
        self.assertIsNone(self.fixture.conn.execute(
            "SELECT id FROM customers WHERE name=?",
            ("Fictional Iris API Buyer",)).fetchone())
        self.assertEqual(self.fixture.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

        again=self.unauthorized.post("/api/v1/integrations/customers",
                                     headers=headers,json=payload)
        self.assertEqual(again.status_code,200,again.text)
        self.assertFalse(again.json()["created"])
        self.assertEqual(again.json()["submission_id"],first["submission_id"])
        self.assertEqual(self.fixture.conn.execute(
            "SELECT COUNT(*) FROM crm_customer_intake WHERE owner_user_id='usr_fake_iris'").fetchone()[0],1)

        import multi_sales_formal_business as BUSINESS
        alex_token=BUSINESS.issue_agent_token(self.fixture.path,"usr_alex",
            INTAKE.TokenInput(label="Alex separate synthetic token",permission="submit"))
        foreign_revoke=self.iris.post(
            "/api/intake/tokens/"+alex_token["id"]+"/revoke",json={})
        self.assertEqual(foreign_revoke.status_code,404,foreign_revoke.text)
        revoked=self.iris.post("/api/intake/tokens/"+token_id+"/revoke",json={})
        self.assertEqual(revoked.status_code,200,revoked.text)
        self.assertTrue(revoked.json()["revoked"])
        self.assertIsNone(INTAKE.verify_token(
            self.fake_db,"Bearer "+credential))
        self.assertIsNotNone(self.fixture.conn.execute(
            "SELECT revoked_at FROM crm_integration_tokens WHERE id=? AND owner_user_id='usr_fake_iris'",
            (token_id,)).fetchone()[0])

        bad=self.unauthorized.post("/api/v1/integrations/customers",
            headers={"Authorization":"Bearer ljint_invalid_fake_credential"},json=payload)
        self.assertEqual(bad.status_code,401)
        self.assertEqual(self.fixture.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_employee_intake_uses_shared_logic_without_per_employee_flags(self):
        self.sign_in_iris()
        overview=self.iris.get("/api/intake/overview")
        self.assertEqual(overview.status_code,200)
        self.assertTrue(overview.json()["can_issue_token"])
        issue=self.iris.post("/api/intake/tokens",json={
            "label":"Iris shared direct synthetic","permission":"direct"})
        self.assertEqual(issue.status_code,200,issue.text)
        path="/api/v1/integrations/customers"
        body=json.dumps({"company_name":"Must Not Exist",
            "website":"https://must-not-exist.example",
            "idempotency_key":"m692-no-feature-flag"}).encode()
        signed=AUTH.make_headers("POST",path,body,"usr_fake_iris",SECRET)
        created=self.fixture.client.post(path,content=body,
            headers={**signed,"x-crm-integration-token-id":issue.json()["id"],
                     "content-type":"application/json"})
        self.assertEqual(created.status_code,200,created.text)
        self.assertEqual(created.json()["status"],"created_hold")
        self.assertEqual(self.fixture.conn.execute(
            "SELECT owner_user_id FROM customers WHERE id=?",
            (created.json()["customer_id"],)).fetchone()[0],"usr_fake_iris")
        self.assertEqual(self.fixture.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_sales_can_issue_direct_token_and_create_without_manual_review(self):
        self.sign_in_iris()
        overview=self.iris.get("/api/intake/overview")
        self.assertTrue(overview.json()["can_issue_direct_token"])
        issue=self.iris.post("/api/intake/tokens",json={
            "label":"Iris direct synthetic","permission":"direct"})
        self.assertEqual(issue.status_code,200,issue.text)
        self.assertEqual(issue.json()["permission"],"direct")
        self.assertEqual(self.fixture.conn.execute(
            "SELECT daily_limit FROM crm_integration_tokens WHERE id=?",
            (issue.json()["id"],)).fetchone()[0],0)
        token=issue.json()["token"]
        token_id=issue.json()["id"]
        response=self.unauthorized.post("/api/v1/integrations/customers",
            headers={"Authorization":"Bearer "+token},
            json={"company_name":"Fictional Iris Direct Buyer",
                  "website":"https://iris-direct-buyer.example",
                  "idempotency_key":"m692-iris-direct-create"})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()["status"],"created_hold")
        customer_id=response.json()["customer_id"]
        self.assertTrue(customer_id)
        customer=self.fixture.conn.execute(
            "SELECT owner_user_id,status,excluded FROM customers WHERE id=?",
            (customer_id,)).fetchone()
        self.assertEqual(tuple(customer),("usr_fake_iris","待背调",1))
        again=self.unauthorized.post("/api/v1/integrations/customers",
            headers={"Authorization":"Bearer "+token},
            json={"company_name":"Fictional Iris Direct Buyer",
                  "website":"https://iris-direct-buyer.example",
                  "idempotency_key":"m692-iris-direct-create"})
        self.assertEqual(again.status_code,200,again.text)
        self.assertFalse(again.json()["created"])
        self.assertEqual(again.json()["customer_id"],customer_id)
        self.assertEqual(self.fixture.conn.execute(
            "SELECT owner_user_id,permission FROM crm_integration_tokens WHERE id=?",
            (token_id,)).fetchone()[:],("usr_fake_iris","direct"))
        self.assertEqual(self.fixture.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_sales_ui_offers_both_permissions_and_owner_scoped_revoke(self):
        self.sign_in_iris()
        overview=self.iris.get("/api/intake/overview")
        self.assertEqual(overview.status_code,200)
        self.assertTrue(overview.json()["can_issue_token"])
        self.assertTrue(overview.json()["can_issue_direct_token"])
        self.assertTrue(overview.json()["can_revoke_token"])
        from pathlib import Path
        web=(Path(__file__).resolve().parents[1]/"web/app.js").read_text()
        self.assertIn('<option value="direct">',web)
        self.assertIn('<option value="submit">',web)
        self.assertIn("直接创建客户 · 自动去重、自动背调并准备开发信",web)
        self.assertIn("report.can_revoke_token !== true",web)

    def test_new_sales_employee_uses_same_token_permissions_without_username_allowlist(self):
        # Simulate a newly provisioned employee with the standard company
        # email-owner binding. No Iris-specific identity or role exception.
        self.fixture.conn.execute("""INSERT INTO crm_users
            (id,username,display_name,role,status)
            VALUES('usr_sue','sue@lanjingchemical.com','Fictional Sue','sales','active')""")
        self.fixture.conn.execute("""INSERT INTO channel_accounts
            (id,company_id,channel,address_normalized,verification_status,enabled)
            VALUES('mail_sue','LANJING','email','sue@lanjingchemical.com','unverified',0)""")
        self.fixture.conn.execute("""INSERT INTO user_channel_bindings
            (user_id,account_id,permission,is_default,active)
            VALUES('usr_sue','mail_sue','owner',1,0)""")
        self.fixture.conn.commit()

        overview_path="/api/intake/overview"
        overview_headers=AUTH.make_headers("GET",overview_path,b"","usr_sue",SECRET)
        overview=self.fixture.client.get(overview_path,headers=overview_headers)
        self.assertEqual(overview.status_code,200,overview.text)
        self.assertTrue(overview.json()["can_issue_token"])
        self.assertTrue(overview.json()["can_issue_direct_token"])
        self.assertTrue(overview.json()["can_revoke_token"])

        token_path="/api/intake/tokens"
        token_payload={"label":"Sue new employee direct token","permission":"direct"}
        token_body=json.dumps(token_payload,separators=(",",":")).encode()
        token_headers={**AUTH.make_headers("POST",token_path,token_body,"usr_sue",SECRET),
                       "content-type":"application/json"}
        issued=self.fixture.client.post(token_path,content=token_body,headers=token_headers)
        self.assertEqual(issued.status_code,200,issued.text)
        self.assertEqual(issued.json()["permission"],"direct")

        intake_path="/api/v1/integrations/customers"
        intake_payload={"company_name":"Fictional Sue Direct Buyer",
            "website":"https://sue-direct-buyer.example",
            "idempotency_key":"m692-sue-direct-create"}
        intake_body=json.dumps(intake_payload,separators=(",",":")).encode()
        intake_headers={**AUTH.make_headers("POST",intake_path,intake_body,"usr_sue",SECRET),
            "x-crm-integration-token-id":issued.json()["id"],
            "content-type":"application/json"}
        created=self.fixture.client.post(intake_path,content=intake_body,headers=intake_headers)
        self.assertEqual(created.status_code,200,created.text)
        self.assertEqual(created.json()["status"],"created_hold")
        self.assertEqual(self.fixture.conn.execute(
            "SELECT owner_user_id FROM customers WHERE id=?",
            (created.json()["customer_id"],)).fetchone()[0],"usr_sue")
        self.assertEqual(self.fixture.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
