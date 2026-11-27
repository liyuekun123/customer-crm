"""CRM web/API permission parity with fictional users and temporary SQLite only."""
from __future__ import annotations

import hashlib
import unittest
from fastapi.testclient import TestClient

import crm_account_api_tokens as TOKENS
from test_multi_sales_native_gateway_e2e_m640 import NativeEndToEndTests


class CrmApiTokenParityTests(NativeEndToEndTests):
    def test_alex_same_api_route_cookie_and_token(self):
        self.assertEqual(self.login(self.alex,"alexli","fictional-alex").status_code,303)
        issued=self.alex.post("/api/my/crm-api-tokens",json={
            "name":"Synthetic Alex Agent","valid_days":7})
        self.assertEqual(issued.status_code,200,issued.text)
        secret=issued.json()["token"]
        tid=issued.json()["id"]
        self.assertTrue(secret.startswith("ljapi_"))
        row=self.fixture.conn.execute("""SELECT owner_user_id,token_hash,permission
            FROM crm_integration_tokens WHERE id=?""",(tid,)).fetchone()
        self.assertEqual(row["owner_user_id"],"usr_alex")
        self.assertEqual(row["token_hash"],hashlib.sha256(secret.encode()).hexdigest())
        self.assertEqual(row["permission"],"direct")
        self.assertNotEqual(row["token_hash"],secret)
        headers={"Authorization":"Bearer "+secret,
                 "X-CRM-Signed-User":"usr_fake_iris"}
        path="/api/customers/CUS-ALEX-M640"
        from_cookie=self.alex.get(path)
        from_token=self.unauthorized.get(path,headers=headers)
        self.assertEqual(from_cookie.status_code,200,from_cookie.text)
        self.assertEqual(from_token.status_code,200,from_token.text)
        self.assertEqual(from_token.json(),from_cookie.json())
        self.assertIn("FORBIDDEN_GLOBAL_ADMIN_DATA",from_token.text)
        self.assertNotIn("luoke_crm_session=",from_token.headers.get("set-cookie",""))
        listed=self.unauthorized.get("/api/my/crm-api-tokens",headers=headers)
        self.assertEqual(listed.status_code,200,listed.text)
        self.assertIn(tid,[t["id"] for t in listed.json()["tokens"]])
        self.assertNotIn(secret,listed.text)
        revoked=self.alex.post(f"/api/my/crm-api-tokens/{tid}/revoke",json={})
        self.assertEqual(revoked.status_code,200,revoked.text)
        self.assertEqual(self.unauthorized.get(path,headers=headers).status_code,401)
        self.assertEqual(self.alex.get(path).status_code,200)

    def test_iris_permissions_not_escalated_to_alex(self):
        self.assertEqual(self.login(self.iris,"iris@lanjingchemical.com",
                                    "fictional-iris").status_code,303)
        issued=self.iris.post("/api/my/crm-api-tokens",json={
            "name":"Synthetic Iris Agent"})
        self.assertEqual(issued.status_code,200,issued.text)
        tid=issued.json()["id"]
        headers={"Authorization":"Bearer "+issued.json()["token"]}
        own=self.unauthorized.get("/api/customers/CUS-IRIS-M640",headers=headers)
        foreign=self.unauthorized.get("/api/customers/CUS-ALEX-M640",headers=headers)
        self.assertEqual(own.status_code,200,own.text)
        self.assertEqual(foreign.status_code,200,foreign.text)
        self.assertFalse(foreign.json()["permissions"]["can_edit_customer"])
        self.assertNotIn("FORBIDDEN_GLOBAL_ADMIN_DATA",foreign.text)
        self.assertIn(self.unauthorized.post("/api/orchestrator/run-once",
            headers=headers,json={}).status_code,(404,405))
        self.assertEqual(self.alex.post(f"/api/my/crm-api-tokens/{tid}/revoke",
            json={}).status_code,401)
        self.fixture.conn.execute("""UPDATE crm_users SET status='suspended'
            WHERE id='usr_fake_iris'""")
        self.fixture.conn.commit()
        self.assertEqual(self.unauthorized.get("/api/customers/CUS-IRIS-M640",
            headers=headers).status_code,401)

    def test_intake_token_cannot_access_normal_crm_and_api_token_cannot_submit_intake(self):
        import customer_intake as INTAKE
        from multi_sales_formal_business import issue_agent_token
        INTAKE.ensure_schema(self.fixture.conn)
        self.fixture.conn.commit()
        old=issue_agent_token(self.fixture.path,"usr_alex",
            INTAKE.TokenInput(label="Old synthetic intake",permission="direct"))
        self.assertEqual(self.unauthorized.get("/api/customers/CUS-ALEX-M640",
            headers={"Authorization":"Bearer "+old["token"]}).status_code,401)
        self.login(self.alex,"alexli","fictional-alex")
        mgmt=self.alex.post("/api/my/crm-api-tokens",json={"name":"Separate synthetic"})
        self.assertEqual(mgmt.status_code,200,mgmt.text)
        new=mgmt.json()["token"]
        self.assertEqual(self.unauthorized.post("/api/v1/integrations/customers",
            headers={"Authorization":"Bearer "+new},
            json={"company_name":"Example Synthetic"}).status_code,401)
        # Browser API token list cannot expose old customer-intake credentials.
        listed=self.unauthorized.get("/api/my/crm-api-tokens",
            headers={"Authorization":"Bearer "+new})
        self.assertNotIn(old["id"],listed.text)

    def test_api_token_creation_requires_json_and_same_origin(self):
        self.login(self.alex,"alexli","fictional-alex")
        blocked=self.alex.post("/api/my/crm-api-tokens",
            headers={"Origin":"https://attacker.example"},
            json={"name":"Should fail"})
        self.assertEqual(blocked.status_code,403)
        wrong_format=self.alex.post("/api/my/crm-api-tokens",
            data={"name":"No form tokens"})
        self.assertEqual(wrong_format.status_code,415)
        accepted=self.alex.post("/api/my/crm-api-tokens",
            headers={"Origin":"https://synthetic.local"},
            json={"name":"Legitimate same origin"})
        self.assertEqual(accepted.status_code,200,accepted.text)

    def test_expiration_password_version_and_duplicate_ownership(self):
        self.login(self.alex,"alexli","fictional-alex")
        secret=self.alex.post("/api/my/crm-api-tokens",
            json={"name":"Expire Synthetic","valid_days":1}).json()["token"]
        h={"Authorization":"Bearer "+secret}
        path="/api/customers/CUS-ALEX-M640"
        self.assertEqual(self.unauthorized.get(path,headers=h).status_code,200)
        self.fixture.conn.execute("""UPDATE crm_users
            SET session_version=session_version+1 WHERE id='usr_alex'""")
        self.fixture.conn.commit()
        self.assertEqual(self.unauthorized.get(path,headers=h).status_code,401)
        self.assertEqual(self.unauthorized.get(path,headers={
            "Authorization":"Bearer ljapi_invalid"}).status_code,401)
        self.assertEqual(self.unauthorized.get(path,headers={
            "Authorization":"Bearer "+secret,
            "X-CRM-Signed-User":"usr_fake_iris"}).status_code,401)

    def test_signed_iris_token_can_hold_and_resume_only_own_unapproved_draft(self):
        self.fixture.conn.execute("""UPDATE user_channel_bindings SET active=1
            WHERE user_id='usr_fake_iris' AND account_id='mail_fake_iris'""")
        self.fixture.conn.execute("""INSERT INTO email_outbox(
            id,customer_id,mailbox_account_id,sales_owner_user_id,
            status,approval_status,subject,body_text,content_hash)
            VALUES('EML-IRIS-SYNTH','CUS-IRIS-M640','mail_fake_iris',
            'usr_fake_iris','awaiting_approval','awaiting_approval',
            'Synthetic testing','Full unchanged email text','synthetic-content-hash')""")
        self.fixture.conn.commit()
        self.login(self.iris,"iris@lanjingchemical.com","fictional-iris")
        issued=self.iris.post("/api/my/crm-api-tokens",json={"name":"Hold Synthetic"})
        self.assertEqual(issued.status_code,200,issued.text)
        h={"Authorization":"Bearer "+issued.json()["token"]}
        path="/api/email-outbox/EML-IRIS-SYNTH/hold-review"
        held=self.unauthorized.post(path,headers=h,json={})
        self.assertEqual(held.status_code,200,held.text)
        self.assertEqual(held.json()["changed"],1)
        row=self.fixture.conn.execute("""SELECT status,approval_status,body_text,
            review_held_at FROM email_outbox WHERE id='EML-IRIS-SYNTH'""").fetchone()
        self.assertEqual(tuple(row)[:3],(
            "awaiting_approval","awaiting_approval","Full unchanged email text"))
        self.assertTrue(row["review_held_at"])
        self.assertEqual(self.unauthorized.post(path,headers=h,json={}).json()["changed"],0)
        other=self.alex.post(path,json={})
        self.assertEqual(other.status_code,401)
        restored=self.unauthorized.post(
            "/api/email-outbox/EML-IRIS-SYNTH/resume-review",
            headers=h,json={})
        self.assertEqual(restored.status_code,200,restored.text)
        self.assertIsNone(self.fixture.conn.execute(
            "SELECT review_held_at FROM email_outbox WHERE id='EML-IRIS-SYNTH'"
        ).fetchone()[0])


if __name__=="__main__":
    unittest.main()
