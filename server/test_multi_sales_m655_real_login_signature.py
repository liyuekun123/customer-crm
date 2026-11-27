"""M6-55: 4181->4180 native identity and private signature, fictional SQLite.

Exercise stock multi-user login and the actual scoped endpoints with fake
credentials; no production users, SMTP, email queues or customer mutations.
"""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

import multi_sales_personal_mail_readiness_m642 as BASE
import multi_sales_personal_readiness_m654 as DOSSIER
from test_multi_sales_native_gateway_e2e_m640 import NativeEndToEndTests


class IrisSignedGatewaySignatureTests(unittest.TestCase):
    def setUp(self):
        seed=NativeEndToEndTests("test_two_accounts_one_4181_and_4180_same_business_db")
        seed.setUp()
        self.addCleanup(seed.doCleanups)
        self.seed=seed
        self.db=seed.fixture.conn
        # The native 4180 fixture now provisions the same Iris mailbox by
        # default. Reuse that single record, never duplicate its unique email.
        self.db.execute("""UPDATE channel_accounts
            SET verification_status='verified'
            WHERE id='mail_fake_iris'""")
        self.db.execute("""UPDATE user_channel_bindings
            SET active=1 WHERE account_id='mail_fake_iris'
            AND user_id='usr_fake_iris'""")
        self.db.execute("""INSERT INTO mailbox_transport_profiles
            (mailbox_account_id,transport_key,status)
            VALUES('mail_fake_iris','http://127.0.0.1:4193','ready')""")
        self.db.execute("""INSERT INTO channel_accounts
            (id,company_id,channel,address_normalized,verification_status,enabled)
            VALUES('mail_alex_m655','LANJING','email','alex-fict-m655@example.test','verified',1)""")
        self.db.execute("""INSERT INTO user_channel_bindings
            (user_id,account_id,permission,is_default,active)
            VALUES('usr_alex','mail_alex_m655','owner',1,1)""")
        self.db.commit()
        self.mail="mail_fake_iris"
        self.base=f"/api/email-accounts/{self.mail}"
        self.health={"ok":True,"company_id":"LANJING",
            "mailbox_id":"iris@lanjingchemical.com","account_isolated":True,
            "read_only":True,"outbound_enabled":False}
        orig=BASE.status
        reviewer=patch.object(BASE,"status",side_effect=lambda c,a,id,health=None:
            orig(c,a,id,health=self.health))
        reviewer.start()
        self.addCleanup(reviewer.stop)

    def login_iris(self):
        response=self.seed.login(self.seed.iris,"iris@lanjingchemical.com","fictional-iris")
        self.assertEqual(response.status_code,303,response.text)

    def test_iris_real_gateway_login_fetches_private_dossier_and_original_html(self):
        self.login_iris()
        original=self.seed.iris.get("/")
        self.assertEqual(original.status_code,200)
        self.assertIn("<html",original.text.lower())
        session=self.seed.iris.get("/api/session/me")
        self.assertEqual(session.status_code,200,session.text)
        self.assertEqual(session.json()["user"]["username"],"iris@lanjingchemical.com")
        self.assertTrue(session.json()["multi_user_enabled"])
        self.assertFalse(session.json()["email_send"])
        owned=self.seed.iris.get("/api/email-accounts/mine")
        self.assertEqual(owned.status_code,200,owned.text)
        self.assertEqual([r["id"] for r in owned.json()["accounts"]],[self.mail])
        report=self.seed.iris.get(self.base+"/commissioning-dossier")
        self.assertEqual(report.status_code,200,report.text)
        value=report.json()
        self.assertTrue(value["read_only"])
        self.assertFalse(value["can_send"])
        self.assertFalse(value["signature_configured"])
        self.assertEqual(value["mailbox_address"],"iris@lanjingchemical.com")
        self.assertEqual(self.seed.upstream_ports,[4180]*4)

    def test_iris_saves_private_signature_without_opening_smtp_or_alex(self):
        self.login_iris()
        own=self.seed.iris.put(self.base+"/signature",json={
            "signature_text":"Best regards,\nIris Fictional Test",
            "show_logo":True},headers={"origin":"https://synthetic.local"})
        self.assertEqual(own.status_code,200,own.text)
        self.assertFalse(own.json()["email_sent"])
        report=self.seed.iris.get(self.base+"/commissioning-dossier")
        self.assertEqual(report.status_code,200,report.text)
        self.assertTrue(report.json()["signature_configured"])
        self.assertFalse(report.json()["can_send"])
        saved=self.seed.iris.get(self.base+"/signature")
        self.assertEqual(saved.status_code,200,saved.text)
        self.assertEqual(saved.json()["signature"]["signature_text"],
                         "Best regards,\nIris Fictional Test")
        count=self.db.execute("SELECT COUNT(*) FROM email_account_signatures").fetchone()[0]
        self.assertEqual(count,1)
        self.assertEqual(self.db.execute(
            "SELECT enabled FROM channel_accounts WHERE id=?",(self.mail,)).fetchone()[0],0)

    def test_anonymous_alex_and_wrong_staff_cannot_read_or_write_iris(self):
        mine=self.base+"/commissioning-dossier"
        self.assertEqual(self.seed.unauthorized.get(mine).status_code,401)
        self.login_iris()
        self.assertEqual(self.seed.iris.get("/api/email-accounts/mail_alex_m655/signature").status_code,403)
        self.assertEqual(self.seed.iris.get(
            "/api/email-accounts/mail_alex_m655/commissioning-dossier").status_code,403)
        denied=self.seed.iris.put("/api/email-accounts/mail_alex_m655/signature",
            json={"signature_text":"Forged","show_logo":False},
            headers={"origin":"https://synthetic.local"})
        self.assertEqual(denied.status_code,403,denied.text)
        self.assertEqual(self.seed.login(self.seed.alex,"alexli","fictional-alex").status_code,303)
        self.assertIn(self.seed.alex.get(mine).status_code,(404,405))
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM email_account_signatures WHERE account_id='mail_alex_m655'").fetchone())

    def test_wrong_password_logout_and_forged_identity_never_cross_mailbox(self):
        self.assertEqual(self.seed.login(self.seed.iris,
                         "iris@lanjingchemical.com","wrong").status_code,401)
        self.assertEqual(self.seed.iris.get(self.base+"/signature").status_code,401)
        self.login_iris()
        injected=self.seed.iris.get(self.base+"/commissioning-dossier",
            headers={"x-crm-signed-user":"usr_alex",
                     "x-crm-auth-timestamp":"9999999999",
                     "x-crm-auth-signature":"f"*64})
        self.assertEqual(injected.status_code,200,injected.text)
        self.assertEqual(injected.json()["mailbox_address"],"iris@lanjingchemical.com")
        self.seed.iris.get("/_auth/logout",follow_redirects=False)
        self.assertEqual(self.seed.iris.get(self.base+"/commissioning-dossier").status_code,401)

    def test_regular_employee_can_read_new_personal_mailbox_dossier_without_iris_special_case(self):
        new_account="mail_newstaff_m655"
        new_address="employee2@lanjingchemical.com"
        self.db.execute("""INSERT INTO channel_accounts
             (id,company_id,channel,address_normalized,verification_status,enabled)
             VALUES(?,'LANJING','email',?,'verified',0)""",
             (new_account,new_address))
        self.db.execute("""INSERT INTO user_channel_bindings
             (user_id,account_id,permission,is_default,active)
             VALUES('usr_fake_iris',?,'owner',0,1)""",(new_account,))
        self.db.execute("""INSERT INTO mailbox_transport_profiles
             (mailbox_account_id,transport_key,status)
             VALUES(?,'http://127.0.0.1:4201','ready')""",(new_account,))
        self.db.commit()
        # No real network call needed. Underlying mailbox ownership is
        # verified; transport is a separate non-sendable readiness warning.
        original=BASE.status
        with patch.object(BASE,"status",side_effect=lambda c,a,id,health=None:
                          original(c,a,id,health={"ok":False})):
            report=DOSSIER.inspect(self.db,"usr_fake_iris",new_account)
        self.assertEqual(report["mailbox_address"],new_address)
        self.assertEqual(report["scope"],"signed_employee_own_mailbox")
        self.assertTrue(report["read_only"])
        self.assertFalse(report["can_send"])
