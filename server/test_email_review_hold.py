"""Review holds only hide unapproved drafts; never approve or dispatch them."""
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

import approval_budget_service as BUDGET
import db
import router_email as RE
import web_push_service as PUSH


class EmailReviewHoldTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="crm-review-hold-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        conn = db.get_conn(self.path)
        db.init_db(conn)
        now = db.now_str()
        conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-HOLD','Hold Test','跟进中',?,?)""",
            (now, now),
        )
        conn.execute(
            """INSERT INTO email_outbox(
                id,customer_id,to_addr,subject,body_text,status,approval_status,
                content_hash,needs_attention,created_at,updated_at)
               VALUES('EML-HOLD','CUS-HOLD','buyer@example.com','Sample follow-up',
                      'Hello','awaiting_approval','awaiting_approval',
                      'content-unchanged',1,?,?)""",
            (now, now),
        )
        conn.execute(
            """INSERT INTO email_outbox(
                id,customer_id,status,approval_status,created_at,updated_at)
               VALUES('EML-APPROVED','CUS-HOLD','approved','approved',?,?)""",
            (now, now),
        )
        conn.commit()
        conn.close()
        self.conn_patch = patch.object(RE, "get_conn", side_effect=lambda: db.get_conn(self.path))
        self.conn_patch.start()

    def tearDown(self):
        self.conn_patch.stop()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_hold_restore_preserves_content_and_status_and_affects_counts(self):
        initial = RE.list_email_approvals(sent_history_limit=0)
        self.assertEqual(initial["counts"]["awaiting_approval"], 1)
        self.assertEqual(initial["counts"]["attention"], 1)

        held = RE.hold_email_review("EML-HOLD")
        self.assertEqual(held["changed"], 1)
        self.assertEqual(held["item"]["status"], "awaiting_approval")
        self.assertEqual(held["item"]["content_hash"], "content-unchanged")
        self.assertTrue(held["item"]["review_held_at"])
        self.assertEqual(RE.hold_email_review("EML-HOLD")["changed"], 0)

        queue = RE.list_email_approvals(sent_history_limit=0)
        self.assertEqual(queue["counts"]["held"], 1)
        self.assertEqual(queue["counts"]["awaiting_approval"], 0)
        self.assertEqual(queue["counts"]["attention"], 0)
        self.assertEqual(len([x for x in queue["items"] if x["review_held_at"]]), 1)
        with db.get_conn(self.path) as conn:
            self.assertEqual(BUDGET.snapshot(conn)["counts"]["email"], 0)
            self.assertEqual(PUSH.active_badge_count(conn), 0)

        resumed = RE.resume_email_review("EML-HOLD")
        self.assertEqual(resumed["changed"], 1)
        self.assertIsNone(resumed["item"]["review_held_at"])
        self.assertEqual(resumed["item"]["status"], "awaiting_approval")
        self.assertEqual(resumed["item"]["content_hash"], "content-unchanged")
        self.assertEqual(RE.resume_email_review("EML-HOLD")["changed"], 0)
        restored = RE.list_email_approvals(sent_history_limit=0)
        self.assertEqual(restored["counts"]["awaiting_approval"], 1)
        self.assertEqual(restored["counts"]["held"], 0)
        with db.get_conn(self.path) as conn:
            self.assertEqual(BUDGET.snapshot(conn)["counts"]["email"], 1)
            self.assertEqual(PUSH.active_badge_count(conn), 1)

    def test_resume_updates_only_exact_matching_optional_review_ledger(self):
        held = RE.hold_email_review("EML-HOLD")["item"]["review_held_at"]
        with db.get_conn(self.path) as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS lanjing_generic_draft_reviews(
                email_id TEXT PRIMARY KEY,state TEXT,reason TEXT,held_at TEXT,updated_at TEXT)""")
            conn.execute("""INSERT INTO lanjing_generic_draft_reviews
                (email_id,state,reason,held_at,updated_at) VALUES(?,?,?,?,?)""",
                ("EML-HOLD","research","bounded_contact_research",held,held))
            conn.execute("""INSERT INTO lanjing_generic_draft_reviews
                (email_id,state,reason,held_at,updated_at) VALUES(?,?,?,?,?)""",
                ("EML-OTHER","research","bounded_contact_research",held,held))
        self.assertEqual(RE.resume_email_review("EML-HOLD")["changed"],1)
        with db.get_conn(self.path) as conn:
            rows=[tuple(r) for r in conn.execute("""SELECT email_id,state,reason
                FROM lanjing_generic_draft_reviews ORDER BY email_id""")]
        self.assertEqual(rows,[("EML-HOLD","released","human_manual_resume"),
                               ("EML-OTHER","research","bounded_contact_research")])

    def test_held_draft_cannot_be_approved_even_via_direct_endpoint(self):
        RE.hold_email_review("EML-HOLD")
        with self.assertRaises(HTTPException) as ctx:
            RE.approve_email_draft(
                "EML-HOLD", RE.EmailApprovalIn(expected_content_hash="content-unchanged")
            )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("挂起", ctx.exception.detail)

    def test_approved_draft_cannot_be_held_or_resumed(self):
        for action in (RE.hold_email_review, RE.resume_email_review):
            with self.assertRaises(HTTPException) as ctx:
                action("EML-APPROVED")
            self.assertEqual(ctx.exception.status_code, 409)

    def test_review_hold_endpoints_are_registered(self):
        endpoints = {route.path: route.methods for route in RE.router.routes}
        for suffix in ("hold-review", "resume-review"):
            path = "/api/email-outbox/{email_id}/" + suffix
            self.assertIn("POST", endpoints[path])


if __name__ == "__main__":
    unittest.main()
