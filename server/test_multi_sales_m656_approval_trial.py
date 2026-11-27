"""M6-56 end-to-end fictional 4181 -> signed 4180 read-only trial preflight."""
from __future__ import annotations

import os
import unittest
from unittest.mock import patch

import email_outbox_service as EOS
from test_multi_sales_m655_real_login_signature import IrisSignedGatewaySignatureTests


class TrialApprovalSignedTests(unittest.TestCase):
    def setUp(self):
        seed=IrisSignedGatewaySignatureTests(
            "test_iris_real_gateway_login_fetches_private_dossier_and_original_html")
        seed.setUp()
        self.addCleanup(seed.doCleanups)
        self.seed=seed
        self.db=seed.db
        self.email_id="EML-FICT-M656"
        self.db.execute("""INSERT INTO email_outbox(
            id,customer_id,sales_owner_user_id,mailbox_account_id,
            to_addr,subject,body_text,body_html,status,approval_status,
            send_at_beijing,attachments_json)
            VALUES(?, 'CUS-IRIS-M640','usr_fake_iris','mail_iris_m655',
              'buyer@example.test','Fictional AO-1010','Hello, fictional buyer',
              '<div>Hello, fictional buyer</div>',
              'awaiting_approval','pending','2035-11-15 09:00:00','[]')""",
              (self.email_id,))
        row=dict(self.db.execute("SELECT * FROM email_outbox WHERE id=?",
                                 (self.email_id,)).fetchone())
        self.digest=EOS.compute_content_hash(row)
        self.db.execute("UPDATE email_outbox SET content_hash=? WHERE id=?",
                        (self.digest,self.email_id))
        self.db.commit()
        self.url="/api/email-outbox/"+self.email_id+"/personal-trial-readiness"
        self.seed.login_iris()

    def check(self,content_hash=None):
        value=self.digest if content_hash is None else content_hash
        return self.seed.seed.iris.get(self.url,
            params={"expected_content_hash":value})

    def test_readonly_preflight_returns_mandatory_signature_and_release_blocks(self):
        before=self.db.total_changes
        response=self.check()
        self.assertEqual(response.status_code,200,response.text)
        item=response.json()
        self.assertEqual(item["mailbox_address"],"iris@lanjingchemical.com")
        self.assertTrue(item["preview_hash_matches"])
        self.assertFalse(item["can_approve"])
        self.assertFalse(item["can_send"])
        self.assertTrue(item["read_only"])
        self.assertFalse(item["smtp_called"])
        self.assertEqual(item["crm_write_count"],0)
        self.assertIn("release_not_commissioned",
                      {r["code"] for r in item["blockers"]})
        self.assertEqual(before,self.db.total_changes)
        self.assertIsNone(self.db.execute("SELECT approved_at FROM email_outbox WHERE id=?",
                                          (self.email_id,)).fetchone()[0])

    def test_stale_preview_hash_denied_without_changing_draft(self):
        result=self.check("a"*64)
        self.assertEqual(result.status_code,200,result.text)
        self.assertFalse(result.json()["preview_hash_matches"])
        self.assertIn("stale_or_missing_preview",
                      {r["code"] for r in result.json()["blockers"]})
        self.assertEqual(self.db.execute("SELECT status FROM email_outbox WHERE id=?",
                        (self.email_id,)).fetchone()[0],"awaiting_approval")

    def test_already_approved_status_denied_and_not_dispatched(self):
        self.db.execute("UPDATE email_outbox SET status='approved' WHERE id=?",
                        (self.email_id,))
        self.db.commit()
        response=self.check()
        self.assertIn("already_approved_or_dispatched",
                      {x["code"] for x in response.json()["blockers"]})
        self.assertFalse(response.json()["can_approve"])

    def test_all_release_switches_on_does_not_grant_by_diagnostic(self):
        flags={k:"1" for k in (
            "CRM_PERSONAL_APPROVAL_RELEASE_ENABLED",
            "CRM_PERSONAL_HANDOFF_PREPARE_ENABLED",
            "CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED",
            "CRM_PERSONAL_DELIVERY_WRITER_RELEASE_ENABLED")}
        with patch.dict(os.environ,flags):
            response=self.check()
        self.assertEqual(response.status_code,200,response.text)
        self.assertFalse(response.json()["can_approve"])
        self.assertFalse(response.json()["can_send"])
        self.assertFalse(response.json()["smtp_called"])

    def test_unauthenticated_and_foreign_staff_cannot_read_this_draft(self):
        self.assertEqual(self.seed.seed.unauthorized.get(self.url).status_code,401)
        self.assertEqual(self.seed.seed.alex.get(self.url).status_code,401)
        self.assertEqual(self.seed.seed.login(self.seed.seed.alex,
                         "alexli","fictional-alex").status_code,303)
        self.assertIn(self.seed.seed.alex.get(self.url).status_code,(404,405))

    def test_formal_approve_route_stays_closed_without_approval_release(self):
        before=self.db.total_changes
        response=self.seed.seed.iris.post(
            "/api/email-outbox/"+self.email_id+"/approve",
            json={"expected_content_hash":self.digest},
            headers={"origin":"https://synthetic.local"})
        self.assertEqual(response.status_code,409,response.text)
        self.assertEqual(before,self.db.total_changes)
        self.assertEqual(self.db.execute("SELECT approval_status FROM email_outbox WHERE id=?",
                        (self.email_id,)).fetchone()[0],"pending")
