"""M6-72: Iris approval and 4193 scheduling UI/API integration.

All records, queue responses and transport health are fictional/mocked. No SMTP.
"""
from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import email_outbox_service as EOS
import multi_sales_original_views_m631 as VIEWS
import multi_sales_personal_release_m672 as RELEASE
import multi_sales_personal_writer_m651 as WRITER
import multi_sales_original_draft_m632 as DRAFT
import multi_sales_personal_handoff_live_m652 as HANDOFF
import multi_sales_personal_handoff_m645 as HANDOFF_SCHEMA
import multi_sales_attachment_receipt_m643 as FILE_RECEIPT
from test_multi_sales_original_edits_m632 import OriginalScopedEditTests,IRIS


HEALTH={"ok":True,"company_id":"LANJING","mailbox_id":"iris@lanjingchemical.com",
 "port":4193,"account_isolated":True,"scheduler_running":True,
 "read_only":False,"outbound_enabled":True,
 "mail_gate_version":"m671-iris-dual-release-locked-v1",
 "m671_enqueue_release_enabled":True,"m670_smtp_release_enabled":True}
FLAGS={
 "CRM_ACTIVE_COMPANY":"LANJING","CRM_OUTBOUND_BRAND":"lanjing",
 "CRM_EMPLOYEE_SCOPED_WRITES_ENABLED":"1",
 "CRM_PERSONAL_APPROVAL_RELEASE_ENABLED":"1",
 "CRM_PERSONAL_HANDOFF_PREPARE_ENABLED":"1",
 "CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED":"1",
 "CRM_PERSONAL_DELIVERY_WRITER_RELEASE_ENABLED":"1",
}


class IrisApprovalAndScheduleTests(unittest.TestCase):
    def setUp(self):
        fixture=OriginalScopedEditTests(
            "test_approval_never_bypasses_original_gate_and_revoke_only_self")
        fixture.setUp()
        self.fx=fixture
        self.addCleanup(fixture.doCleanups)
        self.conn=fixture.conn
        self.uid=IRIS
        self.email_id="EML-IRIS"
        self.conn.execute("""UPDATE channel_accounts SET enabled=1,
            verification_status='verified' WHERE id='mail_iris_mock'""")
        self.conn.execute("""INSERT INTO mailbox_transport_profiles
            (mailbox_account_id,provider_type,transport_key,status,version)
            VALUES('mail_iris_mock','email_mcp','http://127.0.0.1:4193','ready',1)""")
        self.conn.execute(HANDOFF_SCHEMA.SCHEMA)
        # The current M651 writer always archives prior binary receipts,
        # even when this older M672 fixture has zero attached files.
        self.conn.execute(FILE_RECEIPT.SCHEMA)
        self.conn.execute("""UPDATE email_outbox SET status='awaiting_approval',
            approval_status='pending',approved_at=NULL,approved_by=NULL,
            approved_by_user_id=NULL,approved_content_hash=NULL,
            send_at_beijing='2035-11-15 09:00:00',email_mcp_msgid=NULL,
            smtp_message_id=NULL,sent_at=NULL,crm_event_id=NULL
            WHERE id='EML-IRIS'""")
        self.conn.execute("UPDATE email_outbox SET content_hash=NULL WHERE id='EML-IRIS'")
        row=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-IRIS'").fetchone())
        self.digest=EOS.compute_content_hash(row)
        self.conn.execute("UPDATE email_outbox SET content_hash=? WHERE id='EML-IRIS'",(self.digest,))
        self.conn.commit()
        self.env=patch.dict(os.environ,FLAGS)
        self.env.start();self.addCleanup(self.env.stop)

    def request(self,method,path,payload=None,uid=None):
        return self.fx.request(method,path,payload or {},uid=uid or self.uid)

    def test_release_projection_separates_approval_from_actual_scheduling(self):
        with patch.object(RELEASE,"_health",return_value={
            **HEALTH,"outbound_enabled":False,"read_only":True,
            "m671_enqueue_release_enabled":False,"m670_smtp_release_enabled":False}):
            state=RELEASE.inspect(self.conn,self.uid,"mail_iris_mock")
        self.assertTrue(state["approval_available"])
        self.assertFalse(state["schedule_available"])
        self.assertFalse(state["immediate_send_available"])
        self.assertFalse(state["automatic_approval_enabled"])
        self.assertFalse(state["automatic_scheduling_enabled"])
        self.assertEqual(state["scope"],"authenticated_employee_mailbox")

    def test_schedule_requires_correct_4193_health_and_all_4180_gates(self):
        with patch.object(RELEASE,"_health",return_value=HEALTH):
            state=RELEASE.inspect(self.conn,self.uid,"mail_iris_mock")
        self.assertTrue(state["approval_available"])
        self.assertTrue(state["schedule_available"])
        self.assertFalse(state["immediate_send_available"])
        with patch.dict(os.environ,{"CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED":"0"}):
            with patch.object(RELEASE,"_health",return_value=HEALTH):
                denied=RELEASE.inspect(self.conn,self.uid,"mail_iris_mock")
        self.assertTrue(denied["approval_available"])
        self.assertFalse(denied["schedule_available"])
        self.assertIn("入队",denied["schedule_block_reason"])

    def test_wrong_employee_account_or_unverified_identity_never_gains_release(self):
        with patch.object(RELEASE,"_health",return_value=HEALTH):
            other=RELEASE.inspect(self.conn,"usr_alex","mail_iris_mock")
            self.assertFalse(other["approval_available"])
            self.assertFalse(other["schedule_available"])
            self.conn.execute("UPDATE channel_accounts SET enabled=0 WHERE id='mail_iris_mock'")
            self.conn.commit()
            disabled=RELEASE.inspect(self.conn,self.uid,"mail_iris_mock")
        self.assertFalse(disabled["approval_available"])
        self.assertFalse(disabled["schedule_available"])

    def test_future_employee_uses_same_policy_but_readonly_bridge_is_not_sender(self):
        email="newstaff@lanjingchemical.com"
        self.conn.execute("""INSERT INTO crm_users
            (id,username,display_name,role,status)
            VALUES('usr_newstaff',?,'New Staff','sales','active')""",(email,))
        self.conn.execute("""INSERT INTO channel_accounts
            (id,company_id,channel,address_normalized,verification_status,enabled)
            VALUES('mail_newstaff','LANJING','email',?,'verified',1)""",(email,))
        self.conn.execute("""INSERT INTO user_channel_bindings
            (user_id,account_id,permission,is_default,active)
            VALUES('usr_newstaff','mail_newstaff','owner',1,1)""")
        self.conn.execute("""INSERT INTO mailbox_transport_profiles
            (mailbox_account_id,provider_type,transport_key,status,version)
            VALUES('mail_newstaff','email_mcp','http://127.0.0.1:4200','ready',1)""")
        self.conn.execute("""INSERT INTO email_account_signatures
            (account_id,signature_text,signature_html,show_logo,version)
            VALUES('mail_newstaff','Regards, New Staff','<p>Regards, New Staff</p>',0,1)""")
        self.conn.commit()
        readonly={**HEALTH,"mailbox_id":email,"port":4200,
                  "read_only":True,"outbound_enabled":False,
                  "scheduler_running":False}
        with patch.object(RELEASE,"_health",return_value=readonly) as probe:
            status=RELEASE.inspect(self.conn,"usr_newstaff","mail_newstaff")
        self.assertTrue(status["mailbox_identity_ready"])
        self.assertTrue(status["signature_configured"])
        self.assertEqual(status["scope"],"authenticated_employee_mailbox")
        self.assertEqual(status["mailbox_address"],email)
        self.assertFalse(status["dispatch_adapter_ready"])
        self.assertFalse(status["approval_available"])
        self.assertFalse(status["schedule_available"])
        probe.assert_called_once_with("http://127.0.0.1:4200")
        self.conn.execute("""UPDATE mailbox_transport_profiles
            SET transport_key='http://127.0.0.1:4192'
            WHERE mailbox_account_id='mail_newstaff'""")
        self.conn.commit()
        with patch.object(RELEASE,"_health") as no_legacy_probe:
            denied=RELEASE.inspect(self.conn,"usr_newstaff","mail_newstaff")
        self.assertFalse(denied["mailbox_identity_ready"])
        no_legacy_probe.assert_not_called()

    def test_personal_approval_list_exposes_owner_only_capability_and_never_immediate_send(self):
        with patch.object(RELEASE,"_health",return_value=HEALTH):
            waiting=VIEWS.approvals(self.conn,self.uid)["items"]
        item=next(x for x in waiting if x["id"]==self.email_id)
        self.assertTrue(item["approval_available"])
        self.assertFalse(item["schedule_available"])
        self.assertFalse(item["send_available"])
        self.assertFalse(item["personal_release"]["immediate_send_available"])
        self.conn.execute("""UPDATE email_outbox SET status='approved',
            approval_status='approved',approved_at='2035-11-14 09:00:00',
            approved_by_user_id=?,approved_by=?,approved_content_hash=content_hash
            WHERE id='EML-IRIS'""",(self.uid,self.uid))
        self.conn.commit()
        with patch.object(RELEASE,"_health",return_value=HEALTH):
            scheduled=VIEWS.approvals(self.conn,self.uid)["items"]
        item=next(x for x in scheduled if x["id"]==self.email_id)
        self.assertTrue(item["approval_valid"])
        self.assertTrue(item["schedule_available"])
        self.assertFalse(item["send_available"])

    def test_signed_iris_approval_post_uses_m651_and_does_not_queue_or_send(self):
        with patch.object(WRITER.REVIEW,"inspect",return_value={
                "business_checks_passed":True,"blocking_reasons":[]}), \
             patch.object(WRITER.HOURS,"plan_errors",return_value=[]):
            response=self.request("POST","/api/email-outbox/EML-IRIS/approve",{
                "expected_content_hash":self.digest,"approved_by":self.uid,
                "reason":"Iris human reviewed the exact version"})
        self.assertEqual(response.status_code,200,response.text)
        self.assertTrue(response.json()["ok"])
        self.assertFalse(response.json()["email_sent"])
        self.assertFalse(response.json()["remote_queued"])
        row=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-IRIS'").fetchone())
        self.assertEqual(row["status"],"approved")
        self.assertEqual(row["approval_status"],"approved")
        self.assertEqual(row["approved_by_user_id"],self.uid)
        self.assertEqual(row["approved_content_hash"],self.digest)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM personal_email_handoff_intents").fetchone()[0],0)

    def test_foreign_email_cannot_be_approved_by_iris(self):
        row=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-ALEX'").fetchone())
        response=self.request("POST","/api/email-outbox/EML-ALEX/approve",{
            "expected_content_hash":row["content_hash"],"approved_by":self.uid})
        self.assertIn(response.status_code,(403,404))
        self.assertEqual(self.conn.execute(
            "SELECT approval_status FROM email_outbox WHERE id='EML-ALEX'").fetchone()[0],
            "approved")

    def test_personal_handoff_routes_are_the_only_schedule_path_for_iris(self):
        with patch.object(WRITER.REVIEW,"inspect",return_value={
                "business_checks_passed":True,"blocking_reasons":[]}), \
             patch.object(WRITER.HOURS,"plan_errors",return_value=[]), \
             patch.object(WRITER.PROOF,"verify",return_value={"ok":True}):
            approved=self.request("POST","/api/email-outbox/EML-IRIS/approve",{
                "expected_content_hash":self.digest,"approved_by":self.uid})
            self.assertEqual(approved.status_code,200,approved.text)
            prepared=self.request("POST",
                "/api/email-outbox/EML-IRIS/prepare-personal-handoff?expected_content_hash="+self.digest,{})
            self.assertEqual(prepared.status_code,200,prepared.text)
            self.assertEqual(prepared.json()["state"],"prepared")
            with patch.object(HANDOFF,"dispatch_once",return_value={
                "ok":True,"state":"accepted","remote_msgid":"<synthetic-4193@example.test>",
                "email_sent":False,"safe_to_auto_retry":False}) as dispatch:
                result=self.request("POST","/api/email-outbox/EML-IRIS/dispatch-personal-handoff",{})
            self.assertEqual(result.status_code,200,result.text)
            self.assertEqual(result.json()["state"],"accepted")
            dispatch.assert_called_once()
            self.assertEqual(dispatch.call_args.args,
                (self.fx.db.resolve(),self.uid,"EML-IRIS"))

    def test_detail_and_approval_list_agree_on_existing_4193_handoff_state(self):
        # Synthetic person/mail: 'prepared' and 'needs_reconcile' are safe
        # to CONTINUE under 4193; 'in_flight' allows signed GET only.
        self.conn.execute('''UPDATE email_outbox SET status='approved',
             approval_status='approved',approved_at='2035-11-01 10:00:00',
             approved_by_user_id=?,approved_by=?,approved_content_hash=?
             WHERE id=?''',(self.uid,self.uid,self.digest,self.email_id))
        self.conn.execute('''INSERT INTO personal_email_handoff_intents
             (email_id,sales_owner_user_id,mailbox_account_id,approved_content_hash,
              send_at_beijing,state,created_at,changed_at)
             VALUES(?,?,?,?,?,'prepared','2035-11-01 10:00:00','2035-11-01 10:00:00')''',
             (self.email_id,self.uid,'mail_iris_mock',self.digest,'2035-11-15 09:00:00'))
        self.conn.commit()
        for state,allowed in [('prepared',True),('needs_reconcile',True),('in_flight',False)]:
            self.conn.execute('''UPDATE personal_email_handoff_intents
                SET state=? WHERE email_id=?''',(state,self.email_id))
            self.conn.commit()
            with self.subTest(state=state),patch.object(RELEASE,'_health',return_value=HEALTH):
                detail=DRAFT.preview(self.conn,self.uid,self.email_id)
                listed=next(x for x in VIEWS.approvals(self.conn,self.uid)['items']
                            if x['id']==self.email_id)
                self.assertEqual(detail['personal_handoff_state'],state)
                self.assertEqual(detail['schedule_available'],allowed)
                self.assertEqual(listed['schedule_available'],allowed)

    def test_ui_uses_owner_only_approve_and_personal_4193_schedule_not_generic_alex_route(self):
        js=(Path(__file__).resolve().parents[1]/"web"/"app.js").read_text()
        self.assertIn("确认批准并按照当前时间定时发送？",js)
        self.assertIn("/approve-and-schedule",js)
        self.assertIn("批准并定时发送",js)
        self.assertIn("data-approval-content-review",js)
        self.assertIn("prepare-personal-handoff?expected_content_hash=",js)
        self.assertIn("dispatch-personal-handoff",js)
        self.assertIn("cancel-personal-delivery",js)
        self.assertIn("if (m.mailbox_account_id)",js)
        self.assertNotIn("A future explicitly commissioned pilot",js)
        self.assertIn("approved && !personal && !plannedExpired",js)
        # A 4193 prepared/needs_reconcile intent disables new enqueue but
        # must still expose its safe owner-confirmed continuation path.
        self.assertIn('handoffCanContinue',js)
        self.assertIn('"prepared","needs_reconcile"',js)
        self.assertIn('核对排程回执',js)
        self.assertIn('完成未提交的定时交接',js)
        self.assertIn('data-approval-reconcile-handoff',js)
        self.assertIn('reconcile-personal-handoff',js)


if __name__=="__main__":unittest.main()
