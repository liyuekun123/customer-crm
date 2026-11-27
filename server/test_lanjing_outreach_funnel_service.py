import datetime
import os
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

import db
import email_followup_service as FOLLOWUP
import lanjing_outreach_funnel_service as FUNNEL


class OutreachFunnelTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="lanjing-funnel-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        mark = "2026-11-17 10:00:00"
        self.conn.execute("""INSERT INTO crm_users
            (id,username,display_name,role) VALUES
            ('USR-TEST','owner-test','Synthetic Owner','admin')""")
        self.conn.execute("""INSERT INTO customers
            (id,name,status,source_primary,created_at,updated_at)
            VALUES('CUS-FUNNEL','Synthetic Masterbatch Co','待背调',
                   'Customer Intake',?,?)""", (mark, mark))
        self.conn.execute("""INSERT INTO crm_customer_intake
            (id,owner_user_id,source,request_key,name,status,customer_id,
             created_at,updated_at)
            VALUES('INT-FUNNEL','USR-TEST','manual_quick','synthetic-1',
                   'Synthetic Masterbatch Co','created_hold',
                   'CUS-FUNNEL',?,?)""", (mark, mark))
        self.conn.execute("""INSERT INTO crm_intake_research_jobs
            (id,intake_id,customer_id,status,due_at,created_at,updated_at)
            VALUES('RES-FUNNEL','INT-FUNNEL','CUS-FUNNEL','done',?,?,?)""",
                          (mark,mark,mark))
        self.conn.execute("""INSERT INTO crm_intake_trial_jobs
            (customer_id,stage,last_error,next_attempt_at,updated_at)
            VALUES('CUS-FUNNEL','category_evidence_waiting',
                   'insufficient_verified_business_category',?,?)""",
                          (mark,mark))
        self.conn.commit()
        self.now = datetime.datetime(2026,11,17,15,tzinfo=ZoneInfo("Asia/Shanghai"))

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_cohort_stages_are_separate_from_worker_activity(self):
        progress = {
            "stages": [{"done":True}, {"done":True}, {"done":True}],
            "trial_first_touch_research_checks_passed":False,
        }
        with mock.patch.object(FUNNEL.PROGRESS,"project",return_value=progress):
            out = FUNNEL.snapshot(self.conn,now=self.now)
        self.assertEqual(out["counts"]["imported"],1)
        self.assertEqual(out["counts"]["research_completed"],1)
        self.assertEqual(out["counts"]["official_business_evidence_completed"],1)
        self.assertEqual(out["counts"]["eligible_for_draft_research"],0)
        self.assertEqual(out["counts"]["ai_initial_copy_success_for_cohort"],0)
        self.assertEqual(out["counts"]["cohort_drafts_awaiting_approval"],0)
        self.assertTrue(out["no_draft_alert"])
        self.assertEqual(out["intake_no_draft_reasons"],
                         {"missing_official_business_category":1})
        self.assertTrue(out["read_only"])

    def test_invalid_date_is_rejected(self):
        with self.assertRaises(ValueError):
            FUNNEL.snapshot(self.conn,cohort_day="2026-11-17' OR 1=1 --")

    def test_only_sole_obsolete_keyword_qualifies_for_rerun(self):
        self.assertTrue(FOLLOWUP._obsolete_origin_only_review({
            "status":"needs_review","outbox_id":None,
            "risk_flags":["missing_china_origin"]}))
        for flags in (["missing_china_origin","thread_missing"],
                      ["sender_unverified"], []):
            self.assertFalse(FOLLOWUP._obsolete_origin_only_review({
                "status":"needs_review","outbox_id":None,
                "risk_flags":flags}))
        self.assertFalse(FOLLOWUP._obsolete_origin_only_review({
            "status":"needs_review","outbox_id":"EML-EXISTING",
            "risk_flags":["missing_china_origin"]}))


if __name__ == "__main__":
    unittest.main()
