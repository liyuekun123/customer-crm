"""M6-91 personal CONTENT review never approves/sends an outbox message."""
import json
import unittest
from contextlib import ExitStack
from unittest.mock import patch

import sales_auth_context as AUTH
import email_outbox_service as EOS
import multi_sales_employee_content_review_m691 as REVIEW
import approved_unscheduled_watchdog as WATCH
from test_multi_sales_original_edits_m632 import OriginalScopedEditTests,IRIS,SECRET


class PersonalContentReviewTests(unittest.TestCase):
    def setUp(self):
        fixture=OriginalScopedEditTests(
          "test_original_email_signature_tab_is_private_and_revokes_only_own_draft")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        self.conn=fixture.conn
        self.uid=IRIS
        self.email_id="EML-IRIS"
        self.url="/api/email-outbox/"+self.email_id+"/content-review"
        self.conn.execute("""UPDATE email_outbox SET
             status='awaiting_approval',approval_status='awaiting_approval',
             approved_at=NULL,approved_by=NULL,approved_by_user_id=NULL,
             approved_content_hash=NULL,to_addr='i@example.test',
             body_html='<div>Hello<br>Best regards,</div><div>Best regards,<br>Iris</div>',
             sender_identity_hash=NULL,signature_snapshot_hash=NULL
             WHERE id=?""",(self.email_id,))
        import multi_sales_mailbox as MAIL
        account=MAIL.bound_mailbox(self.conn,self.uid,'mail_iris_mock',for_send=False)
        sig=MAIL.signature_snapshot(self.conn,'mail_iris_mock')
        self.conn.execute("""UPDATE email_outbox SET
             sender_identity_hash=?,signature_snapshot_hash=?
             WHERE id=?""",(MAIL.sender_snapshot_hash(account),sig["snapshot_hash"],self.email_id))
        row=self.row()
        self.digest=EOS.compute_content_hash(row)
        self.conn.execute("UPDATE email_outbox SET content_hash=? WHERE id=?",
                          (self.digest,self.email_id))
        self.conn.commit()

    def row(self):
        return dict(self.conn.execute("SELECT * FROM email_outbox WHERE id=?",
                                      (self.email_id,)).fetchone())

    def request(self,method="GET",data=None,uid=IRIS,url=None):
        path=url or self.url
        raw=json.dumps(data).encode() if data is not None else b""
        headers=AUTH.make_headers(method,path,raw,uid,SECRET)
        return self.fx.client.request(method,path,content=raw if data is not None else None,
                headers={**headers,"Content-Type":"application/json"})

    def payload(self,action="confirm",digest=None):
        return {"action":action,"expected_content_hash":digest or self.digest}

    def policies(self):
        stack=ExitStack()
        self.addCleanup(stack.close)
        for module,method in [
          (REVIEW.INITIAL,'approval_errors'),
          (REVIEW.EOS,'mandatory_ai_source_errors'),
          (REVIEW.EOS,'task_purpose_errors'),
          (REVIEW.EOS,'outbound_closing_errors'),
          (REVIEW.CLARIFY,'approval_errors'),
          (REVIEW.COVERAGE,'approval_errors'),
          (REVIEW.ATTACH,'validation_errors'),
        ]:stack.enter_context(patch.object(module,method,return_value=[]))
        stack.enter_context(patch.object(REVIEW.BRAND,'PUBLIC_BRAND','lanjing'))
        return stack

    def test_signed_confirm_keeps_outbox_awaiting_and_no_sender_queue(self):
        self.policies()
        preflight=self.request("GET",url=self.url+"?expected_content_hash="+self.digest)
        self.assertEqual(preflight.status_code,200,preflight.text)
        self.assertTrue(preflight.json()["review_ready"],preflight.text)
        self.assertFalse(preflight.json()["content_review_valid"])
        response=self.request("POST",self.payload())
        self.assertEqual(response.status_code,200,response.text)
        self.assertTrue(response.json()["content_review_valid"])
        self.assertFalse(response.json()["official_approval_granted"])
        self.assertFalse(response.json()["email_sent"])
        self.assertEqual(self.row()["status"],"awaiting_approval")
        self.assertEqual(self.row()["approval_status"],"awaiting_approval")
        self.assertIsNone(self.row()["approved_content_hash"])
        self.assertIsNone(self.row()["approved_at"])
        self.assertEqual(WATCH._candidate_rows(self.conn),[])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM personal_email_content_reviews").fetchone()[0],1)
        list_response=self.request("GET",url="/api/email-approvals")
        self.assertEqual(list_response.status_code,200,list_response.text)
        row=[m for m in list_response.json()["items"] if m["id"]==self.email_id]
        self.assertEqual(len(row),1)
        self.assertTrue(row[0]["content_review_valid"])
        self.assertFalse(row[0]["approval_valid"])
        self.assertEqual(list_response.json()["counts"]["content_reviewed"],1)
        second=self.request("POST",self.payload())
        self.assertEqual(second.status_code,200)
        self.assertFalse(second.json()["changed"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM personal_email_content_reviews").fetchone()[0],1)

    def test_original_editor_content_change_invalidates_review_without_approval(self):
        self.policies()
        self.assertEqual(self.request("POST",self.payload()).status_code,200)
        update=self.fx.request("PATCH","/api/email-outbox/EML-IRIS",{
            "body_text":"Hello, revised content","subject":"New synthetic inquiry"})
        self.assertEqual(update.status_code,200,update.text)
        valid=self.request("GET",url=self.url+"?expected_content_hash="+self.row()["content_hash"])
        self.assertEqual(valid.status_code,200)
        self.assertFalse(valid.json()["content_review_valid"])
        self.assertEqual(self.row()["approval_status"],"awaiting_approval")
        list_response=self.request("GET",url="/api/email-approvals")
        self.assertEqual(list_response.json()["counts"]["content_reviewed"],0)

    def test_signature_rotation_revokes_version_without_sending(self):
        self.policies()
        self.assertEqual(self.request("POST",self.payload()).status_code,200)
        sig="/api/email-accounts/mail_iris_mock/signature"
        # Current owner policy centrally manages the logo/layout; this test
        # only rotates the employee-editable signature text.
        change=self.fx.request("PUT",sig,{"signature_text":"Best regards,\nIris Replacement"})
        self.assertEqual(change.status_code,200,change.text)
        preflight=self.request("GET",url=self.url+"?expected_content_hash="+self.digest)
        self.assertEqual(preflight.status_code,200)
        self.assertFalse(preflight.json()["review_ready"])
        self.assertFalse(preflight.json()["content_review_valid"])

    def test_real_personal_signature_closing_rule_not_old_alex_rule(self):
        self.conn.execute("""UPDATE email_outbox SET
          body_text='Hello\n\nBest regards,\n\nBest regards,\nIris',
          body_html='<div>Hello<br>Best regards,</div><div>Best regards,<br>Iris</div>'
          WHERE id=?""",(self.email_id,))
        self.conn.commit()
        with patch.object(REVIEW.BRAND,'PUBLIC_BRAND','lanjing'):
            self.assertEqual(EOS.outbound_closing_errors(self.row(),conn=self.conn),[])
            self.assertTrue(EOS.outbound_closing_errors(self.row()))

    def test_dnc_status_change_revokes_previous_review_display(self):
        self.policies()
        self.assertEqual(self.request("POST",self.payload()).status_code,200)
        self.conn.execute("UPDATE contacts SET is_do_not_send=1 WHERE id='CON-I'")
        self.conn.commit()
        data=self.request("GET",url="/api/email-approvals").json()
        self.assertEqual(data["counts"]["content_reviewed"],0)
        check=self.request("GET",url=self.url+"?expected_content_hash="+self.digest)
        self.assertEqual(check.status_code,200)
        self.assertFalse(check.json()["review_ready"])
        self.assertFalse(check.json()["content_review_valid"])

    def test_cross_account_unsigned_and_stale_hash_denied(self):
        self.policies()
        self.assertEqual(self.request("POST",self.payload(),uid="usr_alex").status_code,403)
        self.assertEqual(self.fx.client.post(self.url,json=self.payload()).status_code,401)
        self.assertEqual(self.request("POST",self.payload(digest="f"*64)).status_code,409)
        self.assertEqual(self.request("POST",self.payload(),url="/api/email-outbox/EML-ALEX/content-review").status_code,403)
        self.assertIsNone(REVIEW._stored(self.conn,self.email_id))

    def test_customer_transfer_invalidates_review_and_new_action(self):
        self.policies()
        self.assertEqual(self.request("POST",self.payload()).status_code,200)
        self.conn.execute("UPDATE customers SET owner_user_id='usr_alex' WHERE id='CUS-IRIS'")
        self.conn.commit()
        self.assertEqual(self.request("GET",url=self.url+"?expected_content_hash="+self.digest).status_code,403)
        self.assertEqual(self.request("POST",self.payload()).status_code,403)

    def test_revocation_preserves_draft_and_checks_sender_scope(self):
        self.policies()
        self.assertEqual(self.request("POST",self.payload()).status_code,200)
        result=self.request("POST",self.payload(action="revoke"))
        self.assertEqual(result.status_code,200,result.text)
        self.assertFalse(result.json()["content_review_valid"])
        self.assertIsNone(REVIEW._stored(self.conn,self.email_id))
        self.assertEqual(self.row()["status"],"awaiting_approval")
        self.assertEqual(self.request("POST",self.payload(action="revoke")).status_code,200)

    def test_business_block_halts_review_before_storage(self):
        self.policies()
        with patch.object(REVIEW.INITIAL,'approval_errors',return_value=["联系人已退订"]):
            r=self.request("POST",self.payload())
        self.assertEqual(r.status_code,409,r.text)
        self.assertIsNone(REVIEW._stored(self.conn,self.email_id))
        self.assertEqual(self.row()["approval_status"],"awaiting_approval")

    def test_content_review_never_toggles_dispatched_routes(self):
        import os
        self.policies()
        with patch.dict(os.environ,{"CRM_PERSONAL_APPROVAL_RELEASE_ENABLED":"0",
                                 "CRM_PERSONAL_HANDOFF_PREPARE_ENABLED":"0",
                                 "CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED":"0"}):
            self.assertEqual(self.request("POST",self.payload()).status_code,200)
            forbidden=self.fx.request("POST","/api/email-outbox/EML-IRIS/approve",
                  {"expected_content_hash":self.digest})
            self.assertEqual(forbidden.status_code,409)
            self.assertEqual(self.row()["status"],"awaiting_approval")
