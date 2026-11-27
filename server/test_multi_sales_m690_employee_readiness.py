"""M6-90 source-scoped readiness tests, synthetic SQLite + signed HTTP only."""
import json
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

import sales_auth_context as AUTH
import multi_sales_live_readonly_app as LIVE
from test_multi_sales_original_edits_m632 import OriginalScopedEditTests, IRIS, SECRET
import multi_sales_employee_ai_readiness_m690 as READINESS


class EmployeeAIDraftReadinessTests(unittest.TestCase):
    def setUp(self):
        self.fixture=OriginalScopedEditTests(
            "test_original_email_signature_tab_is_private_and_revokes_only_own_draft")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.conn=self.fixture.conn
        self.path="/api/employee-workspace/ai-draft-readiness"

    def get(self,uid=IRIS):
        return self.fixture.client.get(self.path,headers=AUTH.make_headers(
            "GET",self.path,b"",uid,SECRET))

    def test_employee_signed_readiness_counts_only_own_activity(self):
        response=self.get()
        self.assertEqual(response.status_code,200,response.text)
        data=response.json()
        self.assertTrue(data["ai_draft_prerequisites_ready"])
        self.assertTrue(data["mailbox"]["verified"])
        self.assertTrue(data["mailbox"]["signature_configured"])
        self.assertEqual(data["customers_assigned"],1)
        self.assertEqual(data["my_outbox"].get("approved"),1)
        self.assertEqual(data["my_outbox"].get("awaiting_approval",0),0)
        self.assertFalse(data["send_enabled"])
        self.assertFalse(data["approval_release_enabled"])
        self.assertFalse(data["worker_triggered"])
        self.assertTrue(data["read_only"])
        self.assertNotIn("CUS-ALEX",response.text)
        self.assertNotIn("EML-ALEX",response.text)

    def test_no_signature_blocks_ai_but_not_crm_access(self):
        self.conn.execute("DELETE FROM email_account_signatures WHERE account_id='mail_iris_mock'")
        self.conn.commit()
        response=self.get()
        self.assertEqual(response.status_code,200)
        data=response.json()
        self.assertFalse(data["ai_draft_prerequisites_ready"])
        self.assertFalse(data["mailbox"]["signature_configured"])
        steps={item["code"]:item for item in data["steps"]}
        self.assertFalse(steps["signature"]["done"])
        self.assertEqual(steps["signature"]["action"],"edit_signature")

    def test_no_owned_customers_not_misreported_as_ready_work(self):
        self.conn.execute("UPDATE customers SET owner_user_id='usr_alex' WHERE id='CUS-IRIS'")
        self.conn.commit()
        data=self.get().json()
        self.assertEqual(data["customers_assigned"],0)
        self.assertFalse(data["has_owned_work"])
        self.assertTrue(data["ai_draft_prerequisites_ready"])
        self.assertEqual(data["potential_due_ai_tasks"],0)
        self.assertEqual(data["steps"][2]["code"],"customers")
        self.assertFalse(data["steps"][2]["done"])

    def test_due_counter_is_owner_scoped_and_excludes_existing_drafts(self):
        self.conn.execute("""UPDATE tasks SET task_type='no_reply_followup',
            due_date='2026-10-25 09:00:00'
            WHERE id='TSK-SEND'""")
        self.conn.execute("""INSERT INTO tasks(
            id,customer_id,action,status,is_send,task_type,due_date,assigned_user_id)
            VALUES('TSK-ALEX-OTHER','CUS-ALEX','Alex reminder','open',1,
             'no_reply_followup','2026-10-25 09:00:00','usr_alex')""")
        self.conn.commit()
        data=READINESS.inspect(self.conn,IRIS,as_of="2026-11-02 10:00:00")
        self.assertEqual(data["potential_due_ai_tasks"],1)
        self.conn.execute("UPDATE email_outbox SET task_id='TSK-SEND',status='awaiting_approval' WHERE id='EML-IRIS'")
        self.conn.commit()
        data=READINESS.inspect(self.conn,IRIS,as_of="2026-11-02 10:00:00")
        self.assertEqual(data["potential_due_ai_tasks"],0)
        self.assertEqual(data["my_outbox"].get("awaiting_approval"),1)

    def test_multiple_employee_accounts_never_guess_default(self):
        self.conn.execute("""INSERT INTO channel_accounts(
             id,company_id,channel,address_normalized,verification_status)
             VALUES('MAIL-SECOND','LANJING','email','second@example.test','verified')""")
        self.conn.execute("""INSERT INTO user_channel_bindings(
             user_id,account_id,permission,active,is_default)
             VALUES(?,'MAIL-SECOND','owner',1,0)""",(IRIS,))
        self.conn.commit()
        data=self.get().json()
        self.assertFalse(data["ai_draft_prerequisites_ready"])
        self.assertFalse(data["mailbox"]["verified"])
        self.assertFalse(data["steps"][0]["done"])

    def test_other_employee_and_unsigned_are_denied(self):
        self.assertEqual(self.get("usr_alex").status_code,403)
        self.assertEqual(self.fixture.client.get(self.path).status_code,401)

    def test_read_endpoint_never_writes_or_advances_worker(self):
        before=self.conn.total_changes
        first=self.get()
        second=self.get()
        self.assertEqual(first.status_code,200)
        self.assertEqual(second.status_code,200)
        self.assertEqual(self.conn.total_changes,before)
        self.assertNotIn("mailbox_password",first.text)
        self.assertNotIn("signature_text",first.text)

    def test_original_employee_home_has_actionable_readiness_panel(self):
        root=Path(__file__).resolve().parents[1]
        ui=(root/"web/employee_original_customers.js").read_text("utf-8")
        self.assertIn('employeeAiDraftReadiness',ui)
        self.assertIn('/api/employee-workspace/ai-draft-readiness',ui)
        self.assertIn('sign.focus()',ui)
        self.assertIn('refreshAiReadiness()',ui)

    def test_unified_original_crm_home_has_signed_employee_readiness(self):
        root=Path(__file__).resolve().parents[1]
        ui=(root/"web/app.js").read_text("utf-8")
        html=(root/"web/index.html").read_text("utf-8")
        self.assertIn("async function showSignedEmployeeAiDraftReadiness()",ui)
        self.assertIn('if (person.role === "sales")',ui)
        self.assertIn('signedEmployeeAiDraftReadiness',ui)
        self.assertIn('/api/employee-workspace/ai-draft-readiness',ui)
        self.assertRegex(html,r'/app\.js\?v=\d+')

    def test_employee_email_check_uses_signed_readonly_service_not_mail_dispatch(self):
        path="/api/tools/email-address-check"
        payload={"email":"person@example.test"}
        raw=json.dumps(payload).encode()
        signed=AUTH.make_headers("POST",path,raw,IRIS,SECRET)
        fake={"email":"person@example.test","status":"blocked",
              "label":"CRM 已记录：收件人不存在","recipient_not_found_count":1,
              "mx_status":"ok","bounce_reasons":[{"label":"收件人不存在",
              "dsn_status":"5.1.1"}],"mailbox_exists_confirmed":False,
              "sent":False,"crm_changed":False}
        with patch.object(LIVE.BASIC_EMAIL_CHECK,"inspect",return_value=fake) as checker:
            result=self.fixture.client.post(path,content=raw,headers={
                **signed,"Content-Type":"application/json"})
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual(result.json()["report"]["recipient_not_found_count"],1)
        self.assertFalse(result.json()["report"]["sent"])
        checker.assert_called_once()
        self.assertEqual(self.fixture.client.post(path,json=payload).status_code,401)
