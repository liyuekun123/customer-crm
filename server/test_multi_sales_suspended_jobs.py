"""M6-08 frozen scheduled job review, owner-bound inspection and cancellation."""
import sqlite3
import unittest
from unittest.mock import patch
import multi_sales_suspended_jobs as HOLD
import multi_sales_onboarding as ON
from test_multi_sales_activation import M607ActivationTests


class M608SuspendedJobsTests(M607ActivationTests):
    def create_suspended_job(self, status="scheduled", external_job="JOB-FAKE"):
        self.activate()
        self.db.commit()
        self.db.execute("INSERT INTO customers(id,name,owner_user_id)"
                        " VALUES('FAKE-CUS','Example Manufacturing',?)",(self.uid,))
        self.db.execute(
            """INSERT INTO email_outbox(
                id,customer_id,status,approval_status,mailbox_account_id,
                sales_owner_user_id,transport_job_account_id,email_mcp_msgid,
                content_hash)
               VALUES('EML-SUSPEND','FAKE-CUS',?,'approved',?,?,?,?,?)""",
            (status,self.aid,self.uid,self.aid,external_job,"fake-hash"),
        )
        self.db.commit()
        result=ON.suspend_employee(self.db,actor_user_id="usr_alex",
                    user_id=self.uid,confirmation="SUSPEND salesb")
        self.db.commit()
        return result

    def test_suspension_builds_owner_mailbox_review_without_remote_operation(self):
        outcome=self.create_suspended_job()
        self.assertEqual(outcome["pending_original_job_review"]["scheduled"],1)
        rows=HOLD.listing(self.db,actor_user_id="usr_alex")
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["mailbox_account_id"],self.aid)
        self.assertEqual(rows[0]["original_job_id"],"JOB-FAKE")
        self.assertEqual(rows[0]["review_state"],"needs_review")
        self.assertEqual(rows[0]["crm_status"],"scheduled")
        self.assertEqual(self.db.execute(
            "SELECT email_mcp_msgid FROM email_outbox WHERE id='EML-SUSPEND'"
        ).fetchone()[0],"JOB-FAKE")

    def test_read_only_inspection_does_not_change_scheduled_email(self):
        self.create_suspended_job()
        seen=[]
        def query(c,row,ref):
            seen.append((row["mailbox_account_id"],ref))
            return {"ok":True,"status":"scheduled","msgid":"JOB-FAKE",
                    "external_id":"EML-SUSPEND"}
        result=HOLD.inspect(self.db,actor_user_id="usr_alex",
                           email_id="EML-SUSPEND",fetch_job=query)
        self.db.commit()
        self.assertTrue(result["no_outbox_change"])
        self.assertEqual(result["remote_status"],"scheduled")
        self.assertEqual(seen,[(self.aid,"EML-SUSPEND")])
        self.assertEqual(self.db.execute(
            "SELECT status FROM email_outbox WHERE id='EML-SUSPEND'"
        ).fetchone()[0],"scheduled")

    def test_explicit_cancel_requires_pre_and_post_remote_proof(self):
        self.create_suspended_job()
        statuses=["scheduled","cancelled"]
        events=[]
        def fetch(c,row,ref):
            events.append(("job",row["mailbox_account_id"]))
            return {"ok":True,"status":statuses.pop(0),"msgid":"JOB-FAKE",
                    "external_id":"EML-SUSPEND"}
        def cancel(c,row,msgid):
            events.append(("cancel",row["mailbox_account_id"],msgid))
            return {"ok":True,"status":"cancelled","msgid":msgid}
        result=HOLD.cancel_scheduled(self.db,actor_user_id="usr_alex",
              email_id="EML-SUSPEND",confirmation="CANCEL EML-SUSPEND",
              fetch_job=fetch,cancel_job=cancel)
        self.db.commit()
        self.assertTrue(result["ok"])
        self.assertEqual(events,[("job",self.aid),
                                  ("cancel",self.aid,"JOB-FAKE"),("job",self.aid)])
        self.assertEqual(self.db.execute(
            "SELECT status,email_mcp_msgid FROM email_outbox WHERE id='EML-SUSPEND'"
        ).fetchone()[:],("cancelled","JOB-FAKE"))
        self.assertEqual(self.db.execute(
            "SELECT review_state FROM email_suspended_outbox_reviews "
            "WHERE email_id='EML-SUSPEND'"
        ).fetchone()[0],"remote_cancelled")
        with self.assertRaises(HOLD.SuspendedJobError):
            HOLD.cancel_scheduled(self.db,actor_user_id="usr_alex",
                email_id="EML-SUSPEND",confirmation="CANCEL EML-SUSPEND",
                fetch_job=fetch,cancel_job=cancel)

    def test_wrong_remote_identity_or_uncertain_recheck_keeps_pending(self):
        for remote in (
            {"status":"scheduled","external_id":"OTHER","msgid":"JOB-FAKE"},
            {"status":"scheduled","external_id":"EML-SUSPEND","msgid":"OTHER"},
            {"status":"sent","external_id":"EML-SUSPEND","msgid":"JOB-FAKE"},
        ):
            if not self.db.execute("SELECT 1 FROM email_suspended_outbox_reviews").fetchone():
                self.create_suspended_job()
            with self.assertRaises(HOLD.SuspendedJobError), \
                 patch("multi_sales_suspended_jobs.EMAIL.cancel",
                       side_effect=AssertionError("must not cancel unverified job")):
                HOLD.cancel_scheduled(self.db,actor_user_id="usr_alex",
                       email_id="EML-SUSPEND",confirmation="CANCEL EML-SUSPEND",
                       fetch_job=lambda c,r,e:remote)
            self.assertEqual(self.db.execute(
                "SELECT status FROM email_outbox WHERE id='EML-SUSPEND'"
            ).fetchone()[0],"scheduled")
        changes=iter(("scheduled","scheduled"))
        with self.assertRaises(HOLD.SuspendedJobError):
            HOLD.cancel_scheduled(self.db,actor_user_id="usr_alex",
                email_id="EML-SUSPEND",confirmation="CANCEL EML-SUSPEND",
                fetch_job=lambda c,r,e:{"status":next(changes),"external_id":"EML-SUSPEND",
                                        "msgid":"JOB-FAKE"},
                cancel_job=lambda c,r,id:{"status":"cancelled"})
        self.assertEqual(self.db.execute(
            "SELECT status FROM email_outbox WHERE id='EML-SUSPEND'"
        ).fetchone()[0],"scheduled")

    def test_other_employee_or_admin_email_cannot_be_cancelled(self):
        self.create_suspended_job()
        with self.assertRaises(ON.OnboardingError):
            HOLD.inspect(self.db,actor_user_id=self.uid,email_id="EML-SUSPEND",
                         fetch_job=lambda c,r,id:{})
        self.db.execute("UPDATE email_outbox SET mailbox_account_id='mail_alex_lanjing'"
                        " WHERE id='EML-SUSPEND'")
        with self.assertRaises(HOLD.SuspendedJobError):
            HOLD.inspect(self.db,actor_user_id="usr_alex",email_id="EML-SUSPEND",
                         fetch_job=lambda c,r,id:{})
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM email_suspended_outbox_reviews"
        ).fetchone()[0],1)

    def test_uncertain_delivery_review_never_cancelled(self):
        self.create_suspended_job(status="delivery_unconfirmed")
        with self.assertRaises(HOLD.SuspendedJobError):
            HOLD.cancel_scheduled(self.db,actor_user_id="usr_alex",
                 email_id="EML-SUSPEND",confirmation="CANCEL EML-SUSPEND",
                 fetch_job=lambda c,r,id:{"status":"scheduled",
                                          "external_id":"EML-SUSPEND","msgid":"JOB-FAKE"})
        self.assertEqual(self.db.execute(
            "SELECT status FROM email_outbox WHERE id='EML-SUSPEND'"
        ).fetchone()[0],"delivery_unconfirmed")


if __name__=="__main__":unittest.main()
