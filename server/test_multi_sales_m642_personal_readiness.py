"""M6-42: exact personal-mail readiness with no real SMTP or production writes."""
from __future__ import annotations

import os
import unittest
from unittest.mock import patch

import httpx

import multi_sales_email_policy as POLICY
import multi_sales_personal_mail_readiness_m642 as READY
import multi_sales_mailbox as MAIL
from test_multi_sales_original_edits_m632 import OriginalScopedEditTests,IRIS


class IrisPersonalReadinessTests(unittest.TestCase):
    def setUp(self):
        fixture=OriginalScopedEditTests("test_original_email_signature_tab_is_private_and_revokes_only_own_draft")
        fixture.setUp()
        self.fixture=fixture
        self.addCleanup(fixture.doCleanups)
        self.db=fixture.conn
        self.db.execute("""INSERT INTO mailbox_transport_profiles(
            mailbox_account_id,transport_key,status)
            VALUES('mail_iris_mock','http://127.0.0.1:4193','ready')""")
        self.db.commit()
        self.health={"ok":True,"company_id":"LANJING",
            "mailbox_id":"iris@lanjingchemical.com","account_isolated":True,
            "read_only":True,"outbound_enabled":False}

    def test_disabled_email_keeps_clear_independent_blockers_no_send(self):
        self.db.execute("DELETE FROM email_account_signatures WHERE account_id='mail_iris_mock'")
        self.db.commit()
        result=READY.status(self.db,IRIS,"mail_iris_mock",health=self.health)
        self.assertTrue(result["identity_verified"])
        self.assertTrue(result["mailbox_transport_ready"])
        self.assertTrue(result["bridge_identity_confirmed"])
        self.assertFalse(result["signature_configured"])
        self.assertEqual(set(x["code"] for x in result["blockers"]),{
            "outbound_account_disabled","signature_unconfigured",
            "bridge_outbound_disabled","crm_personal_dispatch_not_commissioned"})
        self.assertFalse(result["can_approve"])
        self.assertFalse(result["can_schedule"])
        self.assertFalse(result["can_send"])

    def test_strict_account_identity_denies_alex_or_unknown_mailbox(self):
        with self.assertRaises((MAIL.MailboxIdentityError,ValueError)):
            READY.status(self.db,"usr_alex","mail_iris_mock",health=self.health)
        with self.assertRaises((MAIL.MailboxIdentityError,ValueError)):
            READY.status(self.db,IRIS,"mail_not_ours",health=self.health)

    def test_no_cross_mail_route_even_if_profile_is_ready(self):
        self.db.execute("UPDATE mailbox_transport_profiles SET transport_key='http://127.0.0.1:4192'")
        self.db.commit()
        result=READY.status(self.db,IRIS,"mail_iris_mock",health=self.health)
        self.assertIn("mailbox_route_unverified",[x["code"] for x in result["blockers"]])
        self.assertFalse(result["can_send"])

    def test_bridge_sender_spoof_or_readonly_denied_even_if_account_enabled(self):
        self.db.execute("UPDATE channel_accounts SET enabled=1 WHERE id='mail_iris_mock'")
        self.db.commit()
        for health in (dict(self.health,mailbox_id="alexli@lanjingchemical.com",
                            read_only=False,outbound_enabled=True),
                       dict(self.health,read_only=True,outbound_enabled=True),
                       dict(self.health,read_only=False,outbound_enabled=True)):
            result=READY.status(self.db,IRIS,"mail_iris_mock",health=health)
            self.assertFalse(result["ready_for_external_delivery"])
            self.assertFalse(result["can_send"])
            self.assertIn("crm_personal_dispatch_not_commissioned",
                          [x["code"] for x in result["blockers"]])

    def test_endpoint_verifies_real_health_with_only_fixed_loopback_get(self):
        urls=[]
        def mocked(req:httpx.Request):
            urls.append((req.method,str(req.url)))
            return httpx.Response(200,json=self.health)
        client=httpx.Client
        def factory(*args,**kwargs):
            return client(*args,transport=httpx.MockTransport(mocked),**kwargs)
        with patch.object(READY.httpx,"Client",side_effect=factory):
            result=READY.status(self.db,IRIS,"mail_iris_mock")
        self.assertTrue(result["bridge_identity_confirmed"])
        self.assertEqual(urls,[("GET","http://127.0.0.1:4193/health")])

    def test_policy_identity_never_skipped_by_native_mode(self):
        row=dict(self.db.execute("SELECT * FROM email_outbox WHERE id='EML-IRIS'").fetchone())
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"0",
                                 "CRM_NATIVE_EMPLOYEE_ROUTING":"1"}):
            errors=POLICY.approval_identity_errors(self.db,row)
            self.assertTrue(errors)
            self.assertTrue(any("发送身份" in e for e in errors))
            old=dict(self.db.execute("SELECT * FROM email_outbox WHERE id='EML-ALEX'").fetchone())
            self.assertEqual(POLICY.approval_identity_errors(self.db,old),[])

    def test_single_native_frontend_readiness_is_signed_owner_only(self):
        import multi_sales_personal_mail_readiness_m642 as readiness
        import sales_auth_context as AUTH
        from test_multi_sales_original_edits_m632 import SECRET
        route="/api/email-accounts/mail_iris_mock/release-readiness"
        mocked=patch.object(readiness,"status",return_value=readiness.status(
            self.db,IRIS,"mail_iris_mock",health=self.health))
        with mocked:
            result=self.fixture.client.get(route,headers=AUTH.make_headers(
                "GET",route,b"",IRIS,SECRET))
        self.assertEqual(result.status_code,200,result.text)
        self.assertFalse(result.json()["can_send"])
        self.assertEqual(self.fixture.client.get(route).status_code,401)
