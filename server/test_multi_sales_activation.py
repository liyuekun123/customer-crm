"""M6-07 staged employee login-only activation, outbound opt-in and emergency suspension."""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import httpx
import db
import multi_sales_onboarding as ONBOARD
import multi_sales_mailbox as MAIL
import multi_sales_signature_settings as SIGN
from fastapi import HTTPException
from types import SimpleNamespace
import router_email as API


class M607ActivationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m607_fake_")
        self.file=Path(self.tmp.name)/"fake.db"
        self.db=self.connect()
        db.init_db(self.db)
        self.db.commit()
        self.staged=ONBOARD.stage(self.db,actor_user_id="usr_alex",
            username="salesb",display_name="Fake sales B",email="b@lanjing.test")
        self.db.commit()
        self.aid=self.staged["mailbox_account_id"]
        self.uid=self.staged["user_id"]
        self.hits=[]

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def connect(self):
        c=sqlite3.connect(str(self.file),timeout=6)
        c.row_factory=sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        return c

    def bridge(self,mailbox="b@lanjing.test",read_only=False):
        def handler(req):
            self.hits.append((req.method,req.url.port,req.url.path))
            return httpx.Response(200,json={"ok":True,"company_id":"LANJING",
                         "mailbox_id":mailbox,"read_only":read_only})
        return httpx.MockTransport(handler)

    def activate(self,transport=None,checker=None):
        return ONBOARD.activate_login(self.db,actor_user_id="usr_alex",
          user_id=self.uid,account_id=self.aid,local_port=4193,
          confirmation="ACTIVATE LOGIN salesb",
          credential_checker=checker or (lambda user:user=="salesb"),
          transport=transport if transport is not None else self.bridge(),
          allowed_ports={4193})

    def test_login_activation_requires_verified_independent_mailbox_and_still_cannot_send(self):
        out=self.activate()
        self.db.commit()
        self.assertTrue(out["login_enabled"])
        self.assertFalse(out["email_enabled"])
        self.assertEqual(self.hits,[("GET",4193,"/health")])
        row=self.db.execute(
          "SELECT status,session_version FROM crm_users WHERE id=?",(self.uid,)).fetchone()
        self.assertEqual(tuple(row),("active",2))
        sender=self.db.execute("SELECT enabled,verification_status FROM channel_accounts WHERE id=?",
                               (self.aid,)).fetchone()
        self.assertEqual(tuple(sender),(0,"verified"))
        profile=self.db.execute(
            "SELECT transport_key,status FROM mailbox_transport_profiles WHERE mailbox_account_id=?",
            (self.aid,)).fetchone()
        self.assertEqual(tuple(profile),("http://127.0.0.1:4193","ready"))
        with self.assertRaises(MAIL.MailboxIdentityError):
            MAIL.bound_mailbox(self.db,self.uid,self.aid,for_send=True)
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM crm_sales_onboarding_audit WHERE event_type='login_activated_email_disabled'"
        ).fetchone()[0],1)

    def test_missing_credential_and_wrong_mcp_sender_do_not_activate(self):
        for kwargs in (
            {"checker":lambda user:False},
            {"transport":self.bridge(mailbox="alex@lanjingchemical.com")},
            {"transport":self.bridge(read_only=True)},
        ):
            with self.assertRaises(ONBOARD.OnboardingError):
                self.activate(**kwargs)
        self.assertEqual(self.db.execute(
            "SELECT status FROM crm_users WHERE id=?",(self.uid,)
        ).fetchone()[0],"suspended")
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM crm_sales_onboarding_audit WHERE event_type='login_activated_email_disabled'"
        ).fetchone()[0],0)

    def test_activation_requires_confirmation_and_unique_endpoint(self):
        other=ONBOARD.stage(self.db,actor_user_id="usr_alex",
          username="salesc",display_name="Fake sales C",email="c@lanjing.test")
        self.db.execute("UPDATE mailbox_transport_profiles SET transport_key=? "
                        "WHERE mailbox_account_id=?",("http://127.0.0.1:4193",
                        other["mailbox_account_id"]))
        self.db.commit()
        with self.assertRaises(ONBOARD.OnboardingError):
            self.activate()
        self.db.execute("UPDATE mailbox_transport_profiles SET transport_key=NULL "
                        "WHERE mailbox_account_id=?",(other["mailbox_account_id"],))
        with self.assertRaises(ONBOARD.OnboardingError):
            ONBOARD.activate_login(self.db,actor_user_id="usr_alex",
                user_id=self.uid,account_id=self.aid,local_port=4193,
                confirmation="bad",credential_checker=lambda x:True,
                transport=self.bridge(),allowed_ports={4193})

    def test_outbound_activation_requires_separate_gate_signature_and_live_identity(self):
        self.activate()
        self.db.commit()
        args=dict(actor_user_id="usr_alex",user_id=self.uid,account_id=self.aid,
              confirmation="ENABLE EMAIL b@lanjing.test",
              credential_checker=lambda user:True,allowed_ports={4193})
        with patch.dict(os.environ,{"CRM_MULTI_EMAIL_OUTBOUND_APPROVED":"0"}):
            with self.assertRaises(ONBOARD.OnboardingError):
                ONBOARD.enable_outbound(self.db,**args,transport=self.bridge())
        with patch.dict(os.environ,{"CRM_MULTI_EMAIL_OUTBOUND_APPROVED":"1"}):
            with self.assertRaises(ONBOARD.OnboardingError):
                ONBOARD.enable_outbound(self.db,**args,transport=self.bridge())
            SIGN.save(self.db,self.uid,self.aid,
                      signature_text="Best regards,\\nFake B\\nb@lanjing.test",show_logo=False)
            with self.assertRaises(ONBOARD.OnboardingError):
                ONBOARD.enable_outbound(self.db,**args,
                  transport=self.bridge(mailbox="alex@lanjingchemical.com"))
            approved=ONBOARD.enable_outbound(self.db,**args,transport=self.bridge())
            self.db.commit()
        self.assertTrue(approved["email_enabled"])
        self.assertTrue(approved["needs_human_mail_approval"])
        self.assertTrue(MAIL.bound_mailbox(self.db,self.uid,self.aid,for_send=True)["enabled"])

    def test_suspend_revokes_login_disables_mailbox_and_preserves_scheduled(self):
        self.activate()
        self.db.commit()
        self.db.execute(
            "INSERT INTO customers(id,name,owner_user_id) VALUES('CUS-FAKE','Fake Buyer',?)",
            (self.uid,),
        )
        self.db.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,status,approval_status,
                 sales_owner_user_id,mailbox_account_id,email_mcp_msgid)
               VALUES('EML-FAKE','CUS-FAKE','scheduled','approved',?,?,?)""",
            (self.uid,self.aid,"fake-job-id"),
        )
        self.db.commit()
        before=dict(self.db.execute("SELECT status,COUNT(*) FROM email_outbox GROUP BY status"))
        result=ONBOARD.suspend_employee(self.db,actor_user_id="usr_alex",
              user_id=self.uid,confirmation="SUSPEND salesb")
        self.db.commit()
        self.assertTrue(result["external_schedules_require_manual_review"])
        self.assertEqual(result["original_external_jobs_unchanged"],{"scheduled":1})
        self.assertEqual(dict(self.db.execute(
            "SELECT status,COUNT(*) FROM email_outbox GROUP BY status")),before)
        self.assertEqual(self.db.execute(
            "SELECT owner_user_id FROM customers WHERE id='CUS-FAKE'").fetchone()[0],self.uid)
        self.assertEqual(tuple(self.db.execute(
            "SELECT status,session_version FROM crm_users WHERE id=?",(self.uid,)
        ).fetchone()),("suspended",3))
        self.assertEqual(self.db.execute(
            "SELECT enabled FROM channel_accounts WHERE id=?",(self.aid,)).fetchone()[0],0)
        with self.assertRaises(MAIL.MailboxIdentityError):
            MAIL.bound_mailbox(self.db,self.uid,self.aid,for_send=True)
        self.assertEqual(self.db.execute(
            "SELECT email_mcp_msgid FROM email_outbox WHERE id='EML-FAKE'").fetchone()[0],
            "fake-job-id")

    def test_no_suspending_company_admin_or_other_non_admin(self):
        self.activate()
        with self.assertRaises(ONBOARD.OnboardingError):
            ONBOARD.suspend_employee(self.db,actor_user_id="usr_alex",
                user_id="usr_alex",confirmation="SUSPEND alexli")
        with self.assertRaises(ONBOARD.OnboardingError):
            ONBOARD.suspend_employee(self.db,actor_user_id=self.uid,
                user_id=self.uid,confirmation="SUSPEND salesb")

    def test_suspend_and_resume_never_restore_email_permission_implicitly(self):
        self.activate()
        self.db.commit()
        ONBOARD.suspend_employee(self.db,actor_user_id="usr_alex",
                                 user_id=self.uid,confirmation="SUSPEND salesb")
        self.db.commit()
        resumed=self.activate()
        self.db.commit()
        self.assertTrue(resumed["login_enabled"])
        self.assertFalse(resumed["email_enabled"])
        self.assertEqual(self.db.execute("SELECT session_version FROM crm_users "
                         "WHERE id=?",(self.uid,)).fetchone()[0],4)
        self.assertEqual(self.db.execute("SELECT enabled FROM channel_accounts "
                         "WHERE id=?",(self.aid,)).fetchone()[0],0)
        with self.assertRaises(MAIL.MailboxIdentityError):
            MAIL.bound_mailbox(self.db,self.uid,self.aid,for_send=True)

    def test_suspension_removes_employee_from_future_sync_and_dispatch(self):
        import multi_sales_inbound_worker as WORKER
        import multi_sales_email_dispatch as DISPATCH
        self.activate()
        self.db.commit()
        ONBOARD.suspend_employee(self.db,actor_user_id="usr_alex",
                                 user_id=self.uid,confirmation="SUSPEND salesb")
        self.db.commit()
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1",
             "CRM_MULTI_INBOUND_APPLY_ENABLED":"1",
             "CRM_MULTI_INBOUND_WORKER_ENABLED":"1"}):
            self.assertEqual(WORKER.tick(conn_factory=self.connect),[])
            row={"id":"EML-FAKE","mailbox_account_id":self.aid,
                 "sales_owner_user_id":self.uid,"content_hash":"fake-hash"}
            with (patch.object(DISPATCH.POLICY,"approval_identity_errors",return_value=[]),
                  patch.object(DISPATCH.EMC,"send_now",
                               side_effect=AssertionError("Alex must never be used"))):
                with self.assertRaises(DISPATCH.EMC.EmailMCPError):
                    DISPATCH.dispatch(self.db,row,{
                        "external_id":"EML-FAKE","request_hash":"fake-hash"},mode="send")
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM email_account_sync_runs").fetchone()[0],0)

    def test_production_multiuser_flag_blocks_admin_mutation_endpoints(self):
        r=SimpleNamespace(state=SimpleNamespace(crm_user_id="usr_alex",
                                                crm_user_role="admin"))
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"0"}):
            with self.assertRaises(HTTPException) as e:
                API.sales_onboarding_suspend(
                    API.EmployeeSuspendIn(user_id=self.uid,
                                           confirmation="SUSPEND salesb"),r)
            self.assertEqual(e.exception.status_code,423)
            with self.assertRaises(HTTPException):
                API.sales_onboarding_activate_login(
                    API.EmployeeActivateIn(user_id=self.uid,account_id=self.aid,
                        local_port=4193,confirmation="ACTIVATE LOGIN salesb"),r)
            with self.assertRaises(HTTPException) as e:
                API.sales_onboarding_activate_crm_only(
                    API.EmployeeCRMOnlyActivateIn(user_id=self.uid,account_id=self.aid,
                        confirmation="ACTIVATE CRM ONLY salesb"),r)
            self.assertEqual(e.exception.status_code,423)


if __name__=="__main__":unittest.main()
