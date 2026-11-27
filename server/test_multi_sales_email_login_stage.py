"""M6-24 real-email username admission is staged without channel access."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
import db
import multi_sales_onboarding as ONBOARD


class EmailLoginProvisionTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="m624_staff_")
        self.conn=sqlite3.connect(str(Path(self.temp.name)/"mock.sqlite"))
        self.conn.row_factory=sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        db.init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        self.temp.cleanup()

    def test_full_email_username_is_exactly_mailbox_and_disabled(self):
        out=ONBOARD.stage(
            self.conn,actor_user_id="usr_alex",
            username="iris@lanjingchemical.com",display_name="iris",
            email="iris@lanjingchemical.com"
        )
        self.assertEqual(out["username"],"iris@lanjingchemical.com")
        self.assertFalse(out["can_login"])
        self.assertFalse(out["can_send"])
        user=self.conn.execute(
            "SELECT username,status,role,credential_ref FROM crm_users WHERE id=?",
            (out["user_id"],)).fetchone()
        self.assertEqual(tuple(user),
            ("iris@lanjingchemical.com","suspended","sales",None))
        mailbox=self.conn.execute(
            "SELECT address_normalized,enabled,verification_status "
            "FROM channel_accounts WHERE id=?",(out["mailbox_account_id"],)
        ).fetchone()
        self.assertEqual(tuple(mailbox),
                         ("iris@lanjingchemical.com",0,"unverified"))
        self.assertEqual(self.conn.execute(
            "SELECT active FROM user_channel_bindings WHERE user_id=?",
            (out["user_id"],)).fetchone()[0],0)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM crm_sales_onboarding_audit WHERE subject_user_id=?",
            (out["user_id"],)).fetchone()[0],1)

    def test_login_review_not_confused_with_outbound_readiness(self):
        ONBOARD.stage(self.conn,actor_user_id="usr_alex",
            username="iris@lanjingchemical.com",display_name="iris",
            email="iris@lanjingchemical.com")
        result=ONBOARD.preflight(self.conn,actor_user_id="usr_alex",
            credential_checker=lambda user:user=="iris@lanjingchemical.com")
        iris=result["accounts"][0]
        self.assertTrue(iris["login_record_ready_for_admin_review"])
        self.assertTrue(iris["mailbox_setup_not_required_for_crm_only"])
        self.assertFalse(iris["ready_for_outbound"])
        self.assertIn("mailbox_bridge_not_ready",iris["blockers"])
        self.assertIn("outbound_disabled",iris["blockers"])
        self.assertFalse(result["production_activation_not_authorized"] is False)

    def test_missing_login_credential_still_blocks_review(self):
        ONBOARD.stage(self.conn,actor_user_id="usr_alex",
            username="iris@lanjingchemical.com",display_name="iris",
            email="iris@lanjingchemical.com")
        result=ONBOARD.preflight(self.conn,actor_user_id="usr_alex",
            credential_checker=lambda user:False)
        iris=result["accounts"][0]
        self.assertFalse(iris["login_record_ready_for_admin_review"])
        self.assertIn("credential_record_missing",iris["login_review_blockers"])


    def test_mismatched_login_email_and_duplicate_blocked(self):
        with self.assertRaises(ONBOARD.OnboardingError):
            ONBOARD.stage(self.conn,actor_user_id="usr_alex",
                username="iris@other.example",display_name="iris",
                email="iris@lanjingchemical.com")
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM crm_users").fetchone()[0],1)
        ONBOARD.stage(self.conn,actor_user_id="usr_alex",
            username="iris@lanjingchemical.com",display_name="iris",
            email="iris@lanjingchemical.com")
        for name in ("iris@lanjingchemical.com","iris@other.example"):
            with self.assertRaises(ONBOARD.OnboardingError):
                ONBOARD.stage(self.conn,actor_user_id="usr_alex",
                    username=name,display_name="iris",
                    email="iris@lanjingchemical.com")


if __name__=="__main__":
    unittest.main()
