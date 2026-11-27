"""M6-43 isolated 4180/4193 personal dispatch and Alex-worker exclusion tests."""
from __future__ import annotations

import os
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch,MagicMock

from fastapi import HTTPException

import email_mcp_client as EMC
import multi_sales_email_dispatch as ROUTE
import multi_sales_personal_dispatch_m643 as DRY_RUN
import router_email as ALEX_ROUTE
from test_multi_sales_iris_mail_bridge import IrisEmailIsolationTests


class PersonalDispatchBoundaryTests(unittest.TestCase):
    def setUp(self):
        fixture=IrisEmailIsolationTests(
            "test_scheduled_smtp_rechecks_employee_authorization_at_actual_send")
        fixture.setUp()
        self.fixture=fixture
        self.addCleanup(fixture.doCleanups)
        self.row,self.mime=fixture.seed_approved()
        self.conn=fixture.conn
        self.mock_transport=patch.object(ROUTE.MAIL,"EmailAccountTransport")
        self.mock_transport_instance=self.mock_transport.start()
        self.addCleanup(self.mock_transport.stop)

    def outbox(self):
        return dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-FICT'").fetchone())

    def test_legacy_alex_worker_can_never_handoff_iris_even_with_release_switch(self):
        packet={"external_id":"EML-FICT","request_hash":self.row["content_hash"]}
        with patch.dict(os.environ,{"CRM_PERSONAL_DISPATCH_ENABLED":"1"}):
            for mode in ("send","schedule"):
                with self.assertRaises(EMC.EmailMCPError):
                    ROUTE.dispatch(self.conn,self.outbox(),packet,mode=mode)
                with self.assertRaises(EMC.EmailMCPError):
                    ROUTE.dispatch(self.conn,self.outbox(),packet,mode=mode,
                                   employee_actor="usr_alex")
        self.mock_transport_instance.return_value.request.assert_not_called()
        self.assertEqual(self.outbox()["status"],"approved")

    def test_verified_employee_actor_still_blocked_until_release_is_enabled(self):
        packet={"external_id":"EML-FICT","request_hash":self.row["content_hash"]}
        with patch.dict(os.environ,{"CRM_PERSONAL_DISPATCH_ENABLED":"0"}):
            with self.assertRaises(EMC.EmailMCPError):
                ROUTE.dispatch(self.conn,self.outbox(),packet,mode="send",
                               employee_actor=self.fixture.uid)
        self.mock_transport_instance.return_value.request.assert_not_called()

    def test_old_alex_approval_and_send_paths_reject_personal_mail_before_mutation(self):
        def connection():
            result=sqlite3.connect(self.fixture.path)
            result.row_factory=sqlite3.Row
            return result
        with patch.object(ALEX_ROUTE,"get_conn",side_effect=connection):
            with self.assertRaises(HTTPException) as denied:
                ALEX_ROUTE.approve_email_draft("EML-FICT",ALEX_ROUTE.EmailApprovalIn(
                    expected_content_hash=self.row["content_hash"]))
            self.assertEqual(denied.exception.status_code,403)
        with self.assertRaises(HTTPException) as denied:
            ALEX_ROUTE._dispatch_preflight(self.conn,"EML-FICT",
               self.row["content_hash"],"schedule")
        self.assertEqual(denied.exception.status_code,403)
        self.assertEqual(self.outbox()["status"],"approved")
        self.assertEqual(self.outbox()["approved_by_user_id"],self.fixture.uid)

    def test_exact_approved_iris_envelope_dry_run_not_real_send(self):
        import multi_sales_original_approval_m634 as CHECK
        with patch.object(CHECK,"inspect",return_value={
                 "business_checks_passed":True,"blocking_reasons":[]}):
            for mode in ("send","schedule"):
                result=DRY_RUN.inspect(self.conn,self.fixture.uid,"EML-FICT",mode)
                self.assertTrue(result["ok"])
                self.assertFalse(result["can_send"])
                self.assertFalse(result["can_approve"])
                self.assertFalse(result["writes"])
                self.assertFalse(result["smtp_called"])
                if mode=="schedule":
                    self.assertIn("no_schedule_time",[r["code"] for r in result["blocked_reasons"]])
        self.mock_transport_instance.return_value.request.assert_not_called()

    def test_stale_approval_cancellation_and_unknown_state_are_not_dispatchable(self):
        import multi_sales_original_approval_m634 as CHECK
        with patch.object(CHECK,"inspect",return_value={
                 "business_checks_passed":True,"blocking_reasons":[]}):
            for status,cols in (
                ("cancelled",{}),
                ("delivery_unconfirmed",{}),
                ("approved",{"approved_content_hash":"a"*64}),
                ("scheduled",{"email_mcp_msgid":"<old-mcp-job@test.invalid>"}),
            ):
                fields={"status":status,**cols}
                self.conn.execute("UPDATE email_outbox SET "+",".join(k+"=?" for k in fields)+
                                  " WHERE id='EML-FICT'",tuple(fields.values()))
                self.conn.commit()
                result=DRY_RUN.inspect(self.conn,self.fixture.uid,"EML-FICT","send")
                self.assertFalse(result["business_and_transport_proof_passed"])
                self.assertFalse(result["can_send"])

    def test_dry_run_blocks_other_user_before_exposing_private_content(self):
        with self.assertRaises(HTTPException) as exc:
            DRY_RUN.inspect(self.conn,"usr_alex","EML-FICT","send")
        self.assertEqual(exc.exception.status_code,403)

    def test_single_original_crm_employee_route_dry_run_does_not_approve(self):
        from test_multi_sales_original_edits_m632 import OriginalScopedEditTests,IRIS,SECRET
        import sales_auth_context as AUTH
        fixture=OriginalScopedEditTests("test_original_standalone_email_editor_preserves_personal_sender_and_reapproval")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        path="/api/email-outbox/EML-IRIS/dispatch-dry-run?mode=schedule"
        approved_before=fixture.row("email_outbox","EML-IRIS")
        actual=fixture.client.get(path,headers=AUTH.make_headers("GET",path,b"",IRIS,SECRET))
        self.assertEqual(actual.status_code,200,actual.text)
        body=actual.json()
        self.assertFalse(body["can_approve"])
        self.assertFalse(body["can_send"])
        self.assertFalse(body["can_schedule"])
        self.assertTrue(body["blocked_reasons"])
        self.assertEqual(fixture.row("email_outbox","EML-IRIS"),approved_before)
        self.assertEqual(fixture.client.get(path).status_code,401)
        wrong=fixture.client.get(path,headers=AUTH.make_headers(
            "GET",path,b"","usr_alex",SECRET))
        self.assertEqual(wrong.status_code,403)
        self.assertEqual(fixture.conn.execute('SELECT COUNT(*) FROM events').fetchone()[0],0)

