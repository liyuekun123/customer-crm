"""M6-26 employee-owned business writes against throwaway SQLite only."""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
import db
import sales_auth_context as AUTH
import multi_sales_onboarding as ONBOARD
import multi_sales_live_readonly_app as LIVE

KEY="test-m626-key-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"


class EmployeeBusinessTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="m626_test_")
        self.path=Path(self.temp.name)/"company.sqlite"
        self.conn=sqlite3.connect(self.path)
        self.conn.row_factory=sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        db.init_db(self.conn)
        staged=ONBOARD.stage(self.conn,actor_user_id="usr_alex",
            username="iris@lanjingchemical.com",display_name="Iris Test",
            email="iris@lanjingchemical.com")
        self.uid=staged["user_id"]
        ONBOARD.activate_crm_only(self.conn,actor_user_id="usr_alex",
            user_id=self.uid,account_id=staged["mailbox_account_id"],
            confirmation="ACTIVATE CRM ONLY iris@lanjingchemical.com",
            credential_checker=lambda x:True)
        self.conn.execute("INSERT INTO customers(id,name,owner_user_id) VALUES('FAKE-ALEX','Alex Fake Customer','usr_alex')")
        self.conn.commit()
        self.env=patch.dict(os.environ,{"CRM_TEST_MODE":"1",
            "CRM_EMPLOYEE_SCOPED_WRITES_ENABLED":"1",
            "CRM_EMPLOYEE_INTAKE_TOKEN_ISSUE_ENABLED":"1"})
        self.env.start()
        self.app=LIVE.create_app(identity_db=self.path,company_db=self.path,
                                  auth_secret=KEY,test_only=True)
        self.client=TestClient(self.app)

    def tearDown(self):
        self.client.close();self.env.stop();self.conn.close();self.temp.cleanup()

    def call(self,method,path,body=None,uid=None):
        import json
        raw=json.dumps(body or {}).encode() if method not in ("GET","HEAD") else b""
        headers=AUTH.make_headers(method,path,raw,uid or self.uid,KEY)
        return self.client.request(method,path,content=raw if method not in ("GET","HEAD") else None,
                 headers={**headers,"Content-Type":"application/json"})

    def test_employee_can_issue_self_owned_submit_and_direct_agent_tokens(self):
        overview=self.call("GET","/api/intake/overview")
        self.assertEqual(overview.status_code,200,overview.text)
        self.assertTrue(overview.json()["can_issue_token"])
        self.assertTrue(overview.json()["can_issue_direct_token"])
        issued=self.call("POST","/api/intake/tokens",{
            "label":"Iris Business Card Import","permission":"submit"})
        self.assertEqual(issued.status_code,200,issued.text)
        body=issued.json()
        self.assertTrue(body["token"].startswith("ljint_"))
        saved=self.conn.execute(
            "SELECT owner_user_id,permission,token_hash FROM crm_integration_tokens WHERE id=?",
            (body["id"],)).fetchone()
        self.assertEqual(saved["owner_user_id"],self.uid)
        self.assertEqual(saved["permission"],"submit")
        import hashlib
        self.assertEqual(saved["token_hash"],hashlib.sha256(body["token"].encode()).hexdigest())
        self.assertNotEqual(saved["token_hash"],body["token"])
        direct=self.call("POST","/api/intake/tokens",{
            "label":"Employee Direct Import","permission":"direct"})
        self.assertEqual(direct.status_code,200,direct.text)
        self.assertEqual(direct.json()["permission"],"direct")
        direct_owner=self.conn.execute(
            "SELECT owner_user_id,permission FROM crm_integration_tokens WHERE id=?",
            (direct.json()["id"],)).fetchone()
        self.assertEqual(tuple(direct_owner),(self.uid,"direct"))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM crm_integration_tokens").fetchone()[0],2)

    def test_signed_employee_selfservice_bridge_routes_are_scoped_and_no_send(self):
        path="/api/employee-workspace/channels/email/connect"
        unauthorized=self.client.post(path,json={"port":4200})
        self.assertEqual(unauthorized.status_code,401)
        reconnect="/api/employee-workspace/channels/email/reconnect-request"
        self.assertEqual(self.client.post(reconnect,json={}).status_code,401)
        self.assertEqual(self.call("POST",reconnect,{}).status_code,409)
        # Even an authenticated user may not use Alex 4192 or arbitrary
        # external ports. Validation happens before any network operation.
        for port in (4192,4193,4216):
            reply=self.call("POST",path,{"port":port})
            self.assertEqual(reply.status_code,422,reply.text)
        disconnected=self.call("POST",
            "/api/employee-workspace/channels/email/disconnect",{})
        self.assertEqual(disconnected.status_code,200,disconnected.text)
        self.assertFalse(disconnected.json()["changed"])
        self.assertFalse(disconnected.json()["outbound_approved"])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_quick_create_edit_contact_quote_and_manual_task(self):
        start=self.call("GET","/api/employee-workspace/intake/capabilities")
        self.assertTrue(start.json()["create_customer"])
        created=self.call("POST","/api/intake/quick",{
            "company_name":"Fictional Polymer Client","website":"https://fictional-polymers.example",
            "country":"Testland"})
        self.assertEqual(created.status_code,200,created.text)
        cid=created.json()["customer_id"]
        self.assertTrue(created.json()["created"])
        self.assertEqual(self.conn.execute("SELECT owner_user_id FROM customers WHERE id=?",(cid,)).fetchone()[0],self.uid)
        unchanged=self.call("POST","/api/intake/quick",{
            "company_name":"Fictional Polymer Client","website":"https://fictional-polymers.example"})
        self.assertEqual(unchanged.status_code,200)
        self.assertEqual(unchanged.json()["customer_id"],cid)
        edited=self.call("PATCH",f"/api/employee-workspace/customers/{cid}",{"notes":"Fake call notes"})
        self.assertEqual(edited.status_code,200,edited.text)
        contact=self.call("POST",f"/api/employee-workspace/customers/{cid}/contacts",{
            "name":"Fake Contact","email":"contact@fictional-polymers.example"})
        self.assertEqual(contact.status_code,200,contact.text)
        quote=self.call("POST",f"/api/employee-workspace/customers/{cid}/quotes",{
            "product_name":"AO168","price":5.5,"incoterm":"FOB"})
        self.assertEqual(quote.status_code,200,quote.text)
        self.assertFalse(quote.json()["email_sent"])
        task=self.call("POST",f"/api/employee-workspace/customers/{cid}/tasks",{
            "action":"Call fake buyer","due_date":"2026-11-03"})
        self.assertEqual(task.status_code,200,task.text)
        self.assertFalse(task.json()["auto_send"])
        tid=task.json()["id"]
        completed=self.call("POST",f"/api/employee-workspace/tasks/{tid}/complete")
        self.assertEqual(completed.status_code,200,completed.text)
        self.assertEqual(completed.json()["status"],"done")
        self.assertEqual(self.conn.execute("SELECT status FROM tasks WHERE id=?",(tid,)).fetchone()[0],"done")
        self.assertGreater(self.conn.execute("SELECT COUNT(*) FROM change_log").fetchone()[0],2)
        self.assertEqual(self.conn.execute("SELECT enabled FROM channel_accounts WHERE address_normalized='iris@lanjingchemical.com'").fetchone()[0],0)

    def test_other_employee_write_fails_all_routes(self):
        actions=[("PATCH","/api/employee-workspace/customers/FAKE-ALEX",{"notes":"bad"}),
            ("POST","/api/employee-workspace/customers/FAKE-ALEX/contacts",{"name":"Bad"}),
            ("POST","/api/employee-workspace/customers/FAKE-ALEX/quotes",{"product_name":"AO","price":8}),
            ("POST","/api/employee-workspace/customers/FAKE-ALEX/tasks",{"action":"Bad","due_date":"2026-11-03"})]
        for method,path,body in actions:
            r=self.call(method,path,body)
            self.assertEqual(r.status_code,403,(path,r.text))
        self.assertIsNone(self.conn.execute("SELECT notes FROM customers WHERE id='FAKE-ALEX'").fetchone()[0])

    def test_unsigned_inactive_account_and_unlisted_actions_fail(self):
        self.assertEqual(self.client.post("/api/intake/quick",json={"company_name":"Bad"}).status_code,401)
        # Admin is a genuine sales-capable role. No named-user exception:
        # the created customer belongs to this exact signed user.
        admin=self.call("POST","/api/intake/quick",{
            "company_name":"Fictional Admin Department Buyer",
            "website":"https://fake-admin-dept.example.test"},uid="usr_alex")
        self.assertEqual(admin.status_code,200,admin.text)
        row=self.conn.execute("""SELECT owner_user_id,excluded FROM customers
            WHERE id=?""",(admin.json()["customer_id"],)).fetchone()
        self.assertEqual(tuple(row),("usr_alex",1))
        self.assertEqual(self.call("POST","/api/email/send",{}).status_code,405)
        self.assertEqual(self.call("DELETE","/api/employee-workspace/customers/FAKE-ALEX").status_code,405)
        self.assertEqual(self.call("POST","/api/orchestrator/run-once",{}).status_code,405)
        self.conn.execute("UPDATE crm_users SET status='suspended' WHERE id=?",
                          (self.uid,))
        self.conn.commit()
        blocked=self.call("POST","/api/intake/quick",{
            "company_name":"Must not be created by inactive account"},uid=self.uid)
        self.assertEqual(blocked.status_code,401,blocked.text)
        self.assertEqual(self.conn.execute("""SELECT count(*) FROM customers
            WHERE name='Must not be created by inactive account'"""
            ).fetchone()[0],0)

    def test_only_readonly_compatibility_when_flag_off(self):
        with patch.dict(os.environ,{"CRM_EMPLOYEE_SCOPED_WRITES_ENABLED":"0",
                                   "CRM_EMPLOYEE_INTAKE_TOKEN_ISSUE_ENABLED":"0"}):
            ro=LIVE.create_app(identity_db=self.path,company_db=self.path,
                               auth_secret=KEY,test_only=True)
        with TestClient(ro) as browser:
            self.assertEqual(browser.post("/api/intake/quick",json={"company_name":"Bad"}).status_code,405)
            self.assertEqual(browser.post("/api/intake/tokens",json={"label":"Blocked"}).status_code,405)
            overview_headers=AUTH.make_headers("GET","/api/intake/overview",b"",self.uid,KEY)
            overview=browser.get("/api/intake/overview",headers=overview_headers)
            self.assertEqual(overview.status_code,200,overview.text)
            self.assertFalse(overview.json()["can_issue_token"])
            self.assertEqual(browser.get("/health").json()["read_only"],True)

    def test_email_profile_signature_and_wa_staging_do_not_send(self):
        before=self.call("GET","/api/employee-workspace/channels")
        self.assertEqual(before.status_code,200,before.text)
        self.assertFalse(before.json()["email"]["profile_active"])
        self.assertFalse(before.json()["whatsapp"]["registered"])
        email=self.call("POST","/api/employee-workspace/channels/email/prepare")
        self.assertEqual(email.status_code,200,email.text)
        self.assertTrue(email.json()["profile_active"])
        self.assertFalse(email.json()["email_send"])
        signed=self.call("POST","/api/employee-workspace/channels/email/signature",{
            "signature_text":"Best regards, Iris Test","show_logo":True})
        self.assertEqual(signed.status_code,200,signed.text)
        wa=self.call("POST","/api/employee-workspace/channels/whatsapp/stage",{
            "phone":"+447700900123"})
        self.assertEqual(wa.status_code,200,wa.text)
        after=self.call("GET","/api/employee-workspace/channels")
        self.assertEqual(after.status_code,200)
        self.assertTrue(after.json()["email"]["profile_active"])
        self.assertFalse(after.json()["email"]["can_send"])
        self.assertTrue(after.json()["whatsapp"]["registered"])
        self.assertFalse(after.json()["whatsapp"]["can_send"])
        self.assertEqual(self.conn.execute(
            "SELECT enabled,verification_status FROM channel_accounts WHERE address_normalized='iris@lanjingchemical.com'"
        ).fetchone()[:],(0,"unverified"))
        self.assertEqual(self.conn.execute(
            "SELECT enabled,verification_status FROM channel_accounts WHERE address_normalized='+447700900123'"
        ).fetchone()[:],(0,"unverified"))

    def test_signature_can_be_edited_and_saved_directly_without_prepare_button(self):
        """Click Save Signature as the first action, no extra setup gate."""
        original=self.call("GET","/api/employee-workspace/channels").json()
        self.assertFalse(original["email"]["profile_active"])
        written=self.call("POST","/api/employee-workspace/channels/email/signature",{
            "signature_text":"Best regards,\nIris Test\nQingdao Lanjing Chemical Co., Ltd.",
            "show_logo":True})
        self.assertEqual(written.status_code,200,written.text)
        self.assertTrue(written.json()["changed"])
        self.assertFalse(written.json()["email_send"])
        changed=self.call("POST","/api/employee-workspace/channels/email/signature",{
            "signature_text":"Best regards,\nUpdated Test User\nQingdao Lanjing Chemical Co., Ltd.",
            "show_logo":False})
        self.assertEqual(changed.status_code,409,changed.text)
        unchanged=self.call("GET","/api/employee-workspace/channels").json()
        self.assertEqual(unchanged["email"]["signature_text"],
                         "Best regards,\nIris Test\nQingdao Lanjing Chemical Co., Ltd.")
        self.assertTrue(unchanged["email"]["show_logo"])
        changed=self.call("POST","/api/employee-workspace/channels/email/signature",{
            "signature_text":"Best regards,\nUpdated Test User\nQingdao Lanjing Chemical Co., Ltd.",
            "show_logo":True})
        self.assertEqual(changed.status_code,200,changed.text)
        self.assertTrue(changed.json()["changed"])
        now=self.call("GET","/api/employee-workspace/channels").json()
        self.assertEqual(now["email"]["signature_text"],
                         "Best regards,\nUpdated Test User\nQingdao Lanjing Chemical Co., Ltd.")
        self.assertTrue(now["email"]["profile_active"])
        self.assertFalse(now["email"]["can_send"])
        alex=self.conn.execute("""SELECT COUNT(*) FROM email_account_signatures s
           JOIN user_channel_bindings b ON b.account_id=s.account_id
           WHERE b.user_id='usr_alex'""").fetchone()[0]
        self.assertEqual(alex,0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_other_employee_cannot_update_signed_in_users_signature(self):
        denied=self.call("POST","/api/employee-workspace/channels/email/signature",{
            "signature_text":"Wrong account"},uid="usr_alex")
        self.assertEqual(denied.status_code,403)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_account_signatures").fetchone()[0],0)

    def test_whatsapp_cannot_claim_alex_phone_or_replace_registered_number(self):
        bad=self.call("POST","/api/employee-workspace/channels/whatsapp/stage",{
            "phone":"+8613153268158"})
        self.assertEqual(bad.status_code,409)
        valid=self.call("POST","/api/employee-workspace/channels/whatsapp/stage",{
            "phone":"+447700900123"})
        self.assertEqual(valid.status_code,200)
        duplicate=self.call("POST","/api/employee-workspace/channels/whatsapp/stage",{
            "phone":"+447700900123"})
        self.assertEqual(duplicate.status_code,200)
        changed=self.call("POST","/api/employee-workspace/channels/whatsapp/stage",{
            "phone":"+447700900124"})
        self.assertEqual(changed.status_code,409)

    def test_legacy_alex_smtp_cannot_send_new_iris_customer(self):
        import multi_sales_email_dispatch as DISPATCH
        self.conn.execute("""INSERT INTO customers(id,name,owner_user_id)
                             VALUES('FAKE-IRIS','Iris Fake Customer',?)""",(self.uid,))
        self.conn.commit()
        data={"id":"EML-FAKE-IRIS","customer_id":"FAKE-IRIS",
              "sales_owner_user_id":None,"mailbox_account_id":None}
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"0"}), \
             patch.object(DISPATCH.EMC,"send_now",
                          side_effect=AssertionError("Alex SMTP must not be called")), \
             patch.object(DISPATCH.EMC,"schedule",
                          side_effect=AssertionError("Alex SMTP must not be scheduled")):
            for mode in ("send","schedule"):
                with self.assertRaises(DISPATCH.EMC.EmailMCPError):
                    DISPATCH.dispatch(self.conn,data,{"external_id":data["id"]},mode=mode)
            # Allow Alex's own previously approved compatible rows to keep
            # their original delivery path while multi-user mode remains off.
            alex={**data,"id":"EML-FAKE-ALEX","customer_id":"FAKE-ALEX"}
            with patch.object(DISPATCH.EMC,"send_now",return_value={"status":"sent","test_mode":True}):
                self.assertEqual(DISPATCH.dispatch(self.conn,alex,
                    {"external_id":"EML-FAKE-ALEX"},mode="send")["status"],"sent")


if __name__=="__main__":unittest.main()
