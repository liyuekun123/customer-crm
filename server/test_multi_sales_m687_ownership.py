"""M6-87 customer owner handoff within signed staff UI; synthetic temp SQLite."""
import unittest
from test_multi_sales_m679_staff_admin import StaffAdminTests

class CustomerOwnerTransferTests(unittest.TestCase):
    def setUp(self):
        fixture=StaffAdminTests("test_unsigned_cannot_list_or_suspend")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        self.client=fixture.client
        self.conn=fixture.fx.fx.fx.conn
        self.fx.sign()
        self.conn.execute("""INSERT INTO customers(id,name,owner_user_id,owner)
            VALUES('CUS-HANDOFF','Synthetic Polymer Customer','usr_alex','Alex Li')""")
        self.conn.execute("""INSERT INTO tasks(id,customer_id,action,status,is_send,
            assigned_user_id,worker_state)
            VALUES('TASK-MANUAL','CUS-HANDOFF','Manual callback','open',0,
            'usr_alex',NULL)""")
        self.conn.commit()

    def transfer(self,**kwargs):
        payload={"customer_id":"CUS-HANDOFF","to_user_id":"usr_new",
            "expected_owner_user_id":"usr_alex",
            "reason":"Transfer responsibility to sales representative"}
        payload.update(kwargs)
        return self.fx.act("transfer-customer",payload)

    def test_search_preserves_customer_ownership_and_reports_blockers(self):
        response=self.client.get("/api/admin/staff/ownership-search?q=Synthetic")
        self.assertEqual(response.status_code,200,response.text)
        row=response.json()["items"][0]
        self.assertEqual(row["owner_user_id"],"usr_alex")
        self.assertFalse(row["blocked"])
        self.assertNotIn("to_addr",response.text)
        self.assertEqual(self.conn.execute("SELECT owner_user_id FROM customers WHERE id='CUS-HANDOFF'").fetchone()[0],"usr_alex")

    def test_explicit_transfer_moves_only_manual_task_and_keeps_sender(self):
        result=self.transfer()
        self.assertEqual(result.status_code,200,result.text)
        self.assertTrue(result.json()["changed"])
        self.assertFalse(result.json()["sending_changed"])
        self.assertEqual(result.json()["open_tasks_reassigned"],1)
        self.assertEqual(self.conn.execute("SELECT owner_user_id FROM customers WHERE id='CUS-HANDOFF'").fetchone()[0],"usr_new")
        self.assertEqual(self.conn.execute("SELECT assigned_user_id FROM tasks WHERE id='TASK-MANUAL'").fetchone()[0],"usr_new")
        self.assertEqual(self.conn.execute("""SELECT old_user_id,new_user_id
            FROM customer_assignment_history WHERE customer_id='CUS-HANDOFF'
            ORDER BY assigned_at DESC LIMIT 1""").fetchone()[:],("usr_alex","usr_new"))
        self.assertEqual(self.transfer().status_code,409)

    def test_worker_task_blocks_transfer_even_without_pending_email(self):
        self.conn.execute("""INSERT INTO tasks(id,customer_id,action,status,is_send,
          assigned_user_id,worker_state)
          VALUES('TASK-WORKER','CUS-HANDOFF','scheduled followup','open',1,
          'usr_alex','pending')""")
        self.conn.commit()
        search=self.client.get("/api/admin/staff/ownership-search?q=Synthetic").json()
        self.assertTrue(search["items"][0]["blocked"])
        self.assertEqual(search["items"][0]["blocking_worker_tasks"],1)
        self.assertEqual(self.transfer().status_code,409)
        self.assertEqual(self.conn.execute("SELECT owner_user_id FROM customers WHERE id='CUS-HANDOFF'").fetchone()[0],"usr_alex")
        self.assertEqual(self.conn.execute("SELECT assigned_user_id FROM tasks WHERE id='TASK-MANUAL'").fetchone()[0],"usr_alex")

    def test_pending_mail_blocks_transfer_no_approval_mutation(self):
        self.conn.execute("""INSERT INTO email_outbox(id,customer_id,status,
          approval_status,sales_owner_user_id)
          VALUES('EMAIL-PENDING','CUS-HANDOFF','awaiting_approval',
          'awaiting_approval','usr_alex')""")
        self.conn.commit()
        self.assertEqual(self.transfer().status_code,409)
        self.assertEqual(self.conn.execute("SELECT approval_status FROM email_outbox WHERE id='EMAIL-PENDING'").fetchone()[0],"awaiting_approval")

    def test_unknown_email_status_is_blocking(self):
        self.conn.execute("""INSERT INTO email_outbox(id,customer_id,status,
            approval_status,sales_owner_user_id)
            VALUES('EMAIL-UNKNOWN','CUS-HANDOFF','unconfirmed','awaiting_approval','usr_alex')""")
        self.conn.commit()
        rows=self.client.get("/api/admin/staff/ownership-search?q=Synthetic").json()["items"]
        self.assertEqual(rows[0]["blocking_email"],1)
        self.assertEqual(self.transfer().status_code,409)

    def test_one_time_csrf_and_other_origin_denied(self):
        token=self.client.get("/api/admin/staff").json()["csrf"]
        payload={"customer_id":"CUS-HANDOFF","to_user_id":"usr_new",
                 "expected_owner_user_id":"usr_alex","reason":"Handoff carefully"}
        reject=self.client.post("/api/admin/staff/transfer-customer",
            headers={"Origin":"https://external.invalid","X-Crm-Staff-Csrf":token},
            json=payload)
        self.assertEqual(reject.status_code,403)
        accepted=self.client.post("/api/admin/staff/transfer-customer",
            headers={"Origin":"http://127.0.0.1:4180","X-Crm-Staff-Csrf":token},
            json=payload)
        self.assertEqual(accepted.status_code,200)
        replay=self.client.post("/api/admin/staff/transfer-customer",
            headers={"Origin":"http://127.0.0.1:4180","X-Crm-Staff-Csrf":token},
            json=payload)
        self.assertEqual(replay.status_code,403)

    def test_foreign_employee_and_forged_owner_are_rejected(self):
        self.fx.sign("usr_new")
        r=self.client.get("/api/admin/staff/ownership-search?q=Synthetic")
        self.assertEqual(r.status_code,401)
        r=self.client.post("/api/admin/staff/transfer-customer",
             headers={"Origin":"http://127.0.0.1:4180"},
             json={"customer_id":"CUS-HANDOFF","to_user_id":"usr_new",
                   "expected_owner_user_id":"usr_alex","reason":"test transfer"})
        self.assertEqual(r.status_code,401)
        self.fx.sign()
        self.assertEqual(self.transfer(expected_owner_user_id="usr_new").status_code,409)
        self.assertEqual(self.transfer(to_user_id="usr_alex").status_code,409)
        self.assertEqual(self.transfer(reason="x").status_code,422)
        self.assertEqual(self.conn.execute("SELECT owner_user_id FROM customers WHERE id='CUS-HANDOFF'").fetchone()[0],"usr_alex")
