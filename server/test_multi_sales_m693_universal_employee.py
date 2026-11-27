"""M6-93 generic employee owned-workflow integration, synthetic DB only.

Exercise a third employee through the real in-memory 4181 -> 4180 path.
No real customers, no queue or mail delivery.
"""
from __future__ import annotations

import time
import unittest
from fastapi.testclient import TestClient

import auth_gateway as GATEWAY
from test_multi_sales_native_gateway_e2e_m640 import NativeEndToEndTests
from test_multi_sales_native_backend_m640 import SECRET


class UniversalEmployeeWorkflowTests(NativeEndToEndTests):
    def setUp(self):
        super().setUp()
        self.fixture.conn.execute("""INSERT INTO crm_users
            (id,username,display_name,role,status)
            VALUES('usr_fake_sue','sue@lanjingchemical.com','Fake Sue','sales','active')""")
        self.fixture.conn.execute("""INSERT INTO channel_accounts
            (id,company_id,channel,address_normalized,verification_status,enabled)
            VALUES('mail_fake_sue','LANJING','email',
                   'sue@lanjingchemical.com','verified',0)""")
        self.fixture.conn.execute("""INSERT INTO user_channel_bindings
            (user_id,account_id,permission,is_default,active)
            VALUES('usr_fake_sue','mail_fake_sue','owner',1,1)""")
        self.fixture.conn.execute("""INSERT INTO customers(id,name,owner_user_id,status,excluded)
            VALUES('CUS-SUE-M693','Fictional Sue Owned Buyer',
                   'usr_fake_sue','待开发',0)""")
        self.fixture.conn.commit()
        self.sue=TestClient(self.gateway,base_url="https://synthetic.local")
        self.addCleanup(self.sue.close)
        self._set_sue_session()

    def _set_sue_session(self):
        self.sue.cookies.clear()
        # CRM users start at session_version=1; use the actual fixture version,
        # exactly as the production gateway does after successful login.
        version=self.fixture.conn.execute(
            "SELECT session_version FROM crm_users WHERE id='usr_fake_sue'"
        ).fetchone()[0]
        cookie=GATEWAY._make_multi_session(
            "usr_fake_sue",version,SECRET,int(time.time())+240)
        self.sue.cookies.set(GATEWAY.DEFAULT_SESSION_COOKIE,cookie)

    def test_new_employee_can_create_customer_update_master_quote_and_task(self):
        # One signed session, no per-user allowlisting, default new-user rights.
        shared=self.sue.get("/api/customers/CUS-ALEX-M640")
        self.assertEqual(shared.status_code,200,shared.text)
        self.assertFalse(shared.json()["permissions"]["can_edit_customer"])

        created=self.sue.post("/api/intake/quick",json={
            "company_name":"Fictional Newly Added Buyer",
            "website":"https://fictional-new-sue.example",
            "country":"India","idempotency_key":"m693-sue-quick"})
        self.assertEqual(created.status_code,200,created.text)
        self.assertEqual(created.json()["status"],"created_hold")
        customer_id=created.json()["customer_id"]
        row=self.fixture.conn.execute(
            "SELECT owner_user_id,status,excluded FROM customers WHERE id=?",
            (customer_id,)).fetchone()
        self.assertEqual(tuple(row),("usr_fake_sue","待背调",1))

        edit=self.sue.patch(f"/api/customers/{customer_id}/fields",
            json={"fields":{"notes":"Synthetic qualified CRM note"}})
        self.assertEqual(edit.status_code,200,edit.text)
        self.assertEqual(self.fixture.conn.execute(
            "SELECT notes FROM customers WHERE id=?",(customer_id,)).fetchone()[0],
            "Synthetic qualified CRM note")

        contact=self.sue.post(f"/api/customers/{customer_id}/contacts",
            json={"name":"Fictional Purchasing Contact","email":"buyer@fake-sue.example"})
        self.assertEqual(contact.status_code,200,contact.text)
        quote=self.sue.post(f"/api/customers/{customer_id}/quotes",
            json={"product_name":"AO-1010","price":3.4,"currency":"USD"})
        self.assertEqual(quote.status_code,200,quote.text)
        self.assertFalse(quote.json().get("email_sent",False))

        task=self.sue.post(f"/api/employee-workspace/customers/{customer_id}/tasks",
            json={"action":"Review fictional company data","due_date":"2026-11-05"})
        self.assertEqual(task.status_code,200,task.text)
        self.assertFalse(task.json()["auto_send"])
        tid=task.json()["id"]
        rescheduled=self.sue.patch(
            f"/api/employee-workspace/tasks/{tid}/reschedule",
            json={"due_date":"2026-11-09"})
        self.assertEqual(rescheduled.status_code,200,rescheduled.text)
        done=self.sue.post(f"/api/employee-workspace/tasks/{tid}/complete",json={})
        self.assertEqual(done.status_code,200,done.text)
        self.assertEqual(done.json()["status"],"done")

        # The same new user cannot change Alex's or Iris's customer.
        foreign=self.sue.patch("/api/customers/CUS-ALEX-M640/fields",
                               json={"fields":{"notes":"forged foreign write"}})
        self.assertEqual(foreign.status_code,403,foreign.text)
        foreign_contact=self.sue.post("/api/customers/CUS-ALEX-M640/contacts",
                                      json={"name":"Not Authorized"})
        self.assertEqual(foreign_contact.status_code,403,foreign_contact.text)
        self.assertEqual(self.fixture.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_third_employee_personal_draft_uses_own_mailbox_and_cannot_send(self):
        # New employee can configure their own signature without another
        # employee's email, SMTP credentials, or mailbox access.
        config=self.sue.post("/api/employee-workspace/channels/email/signature",
            json={"signature_text":"Best regards,\\nFake Sue\\nLanjing",
                  "show_logo":False})
        self.assertEqual(config.status_code,200,config.text)
        self.assertFalse(config.json().get("email_send",False))
        contact=self.sue.post("/api/customers/CUS-SUE-M693/contacts",
            json={"name":"Synthetic Buyer","email":"buyer@fake-sue.example"})
        self.assertEqual(contact.status_code,200,contact.text)
        draft=self.sue.post("/api/customers/CUS-SUE-M693/email-outbox",json={
            "contact_id":contact.json()["id"],
            "to_addr":"buyer@fake-sue.example",
            "subject":"Synthetic AO-1010 supply",
            "body_text":"Hello, this is only a synthetic draft.",
        })
        self.assertEqual(draft.status_code,200,draft.text)
        self.assertEqual(draft.json()["status"],"awaiting_approval")
        self.assertEqual(draft.json()["sales_owner_user_id"],"usr_fake_sue")
        self.assertEqual(draft.json()["mailbox_account_id"],"mail_fake_sue")
        self.assertFalse(draft.json()["email_sent"])
        eid=draft.json()["id"]

        preview=self.sue.get(f"/api/email-outbox/{eid}")
        self.assertEqual(preview.status_code,200,preview.text)
        self.assertFalse(preview.json()["send_available"])
        self.assertEqual(preview.json()["subject"],"Synthetic AO-1010 supply")
        change=self.sue.patch(f"/api/email-outbox/{eid}",
            json={"subject":"Revised synthetic supply","reason":"Test only"})
        self.assertEqual(change.status_code,200,change.text)
        self.assertEqual(self.fixture.conn.execute(
            "SELECT subject FROM email_outbox WHERE id=?",(eid,)).fetchone()[0],
            "Revised synthetic supply")

        self.assertIn(self.sue.post("/api/email/send",json={}).status_code,(404,405))
        self.assertEqual(self.fixture.conn.execute(
            "SELECT status,approval_status,sales_owner_user_id FROM email_outbox WHERE id=?",
            (eid,)).fetchone()[:],
            ("awaiting_approval","awaiting_approval","usr_fake_sue"))

        # Colleagues' signatures and drafts must never be exposed.
        self.assertEqual(self.login(
            self.iris,"iris@lanjingchemical.com","fictional-iris").status_code,303)
        self.assertIn(self.iris.get(f"/api/email-outbox/{eid}").status_code,(403,404))
        self.assertEqual(self.fixture.conn.execute(
            "SELECT COUNT(*) FROM email_outbox WHERE status='sent'").fetchone()[0],0)
        self.assertEqual(self.fixture.conn.execute(
            "SELECT enabled FROM channel_accounts WHERE id='mail_fake_sue'").fetchone()[0],0)

    def test_suspended_employee_cannot_write_or_see_private_drafts(self):
        self.fixture.conn.execute(
            "UPDATE crm_users SET status='suspended' WHERE id='usr_fake_sue'")
        self.fixture.conn.commit()
        blocked=self.sue.post("/api/intake/quick",
            json={"company_name":"Must Not Be Created"})
        self.assertIn(blocked.status_code,(401,403))
        self.assertIsNone(self.fixture.conn.execute(
            "SELECT id FROM customers WHERE name='Must Not Be Created'").fetchone())
        self.assertEqual(self.sue.get("/api/customers/CUS-SUE-M693").status_code,401)

    def test_missing_company_email_owner_binding_cannot_write(self):
        self.fixture.conn.execute(
            "DELETE FROM user_channel_bindings WHERE user_id='usr_fake_sue'")
        self.fixture.conn.commit()
        blocked=self.sue.post("/api/intake/quick",
            json={"company_name":"Must Not Be Created"})
        self.assertEqual(blocked.status_code,403,blocked.text)
        self.assertEqual(self.fixture.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)


if __name__=="__main__":
    unittest.main()
