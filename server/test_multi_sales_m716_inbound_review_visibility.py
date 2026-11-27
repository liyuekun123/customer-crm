"""M716: legacy NULL-assignee review visibility and cross-employee scope.

Completely synthetic SQLite. A missing historic assignee is not an
authorization to claim any colleague's messages or business customers.
"""
from __future__ import annotations

import json
import unittest

import multi_sales_inbound_review as REVIEW
import test_multi_sales_inbound_pipeline as BASE


class UnassignedReviewVisibilityTests(unittest.TestCase):
    def setUp(self):
        fixture=BASE.AccountInboundPipelineTests(
            "test_new_inquiry_without_thread_goes_to_owner_review")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.db=fixture.c

    def add(self,*,account="mail_b",stream="replies",
            kind="reply",assignee=None,uid=99,subject="synthetic question"):
        self.db.execute(
            """INSERT INTO email_account_inbound_review(
               account_id,stream,folder,uidvalidity,uid,reason,
               evidence_json,status,assigned_user_id)
               VALUES(?,?,'INBOX','fake-generation',?,
                      'synthetic_old_review',?,'needs_review',?)""",
            (account,stream,uid,json.dumps({
                "kind":kind,"from_addr":"bbuyer@example.test",
                "subject":subject}),assignee),
        )

    def test_unassigned_actionable_goes_to_current_owner_without_db_reassignment(self):
        self.add(uid=101,assignee=None)
        items=REVIEW.list_assigned(self.db,"usr_b")
        self.assertEqual([x["uid"] for x in items],[101])
        self.assertFalse(items[0]["imap_receipt_signed"])
        self.assertEqual(REVIEW.list_assigned(self.db,"usr_c"),[])
        self.assertIsNone(self.db.execute(
            "SELECT assigned_user_id FROM email_account_inbound_review "
            "WHERE uid=101").fetchone()[0])
        self.assertEqual(REVIEW.actionable_pending_count(self.db,"mail_b"),1)

    def test_delegated_items_remain_only_in_explicit_recipient_assigned_queue(self):
        self.add(uid=101,assignee=None)
        self.add(uid=102,assignee="usr_c")
        self.add(uid=103,assignee="usr_b")
        self.add(uid=104,account="mail_c",assignee=None)
        self.assertEqual(
            {x["uid"] for x in REVIEW.list_assigned(self.db,"usr_b")},
            {101,103})
        self.assertEqual(
            {x["uid"] for x in REVIEW.list_assigned(self.db,"usr_c")},
            {102,104})
        # A delegate does not acquire ownership of the receiving mailbox.
        row=self.db.execute(
            "SELECT assigned_user_id FROM email_account_inbound_review "
            "WHERE account_id='mail_b' AND uid=102").fetchone()
        self.assertEqual(row[0],"usr_c")

    def test_archival_cross_stream_non_target_is_not_an_actionable_review(self):
        self.add(uid=101,assignee=None,kind="reply")
        self.add(uid=102,assignee=None,kind="bounce")
        self.add(uid=103,assignee=None,kind="ignored",stream="bounces")
        shown=REVIEW.list_assigned(self.db,"usr_b")
        self.assertEqual([x["uid"] for x in shown],[101])
        self.assertEqual(REVIEW.actionable_pending_count(self.db,"mail_b"),1)
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM email_account_inbound_review").fetchone()[0],3)

    def test_owner_binding_revoked_hides_unassigned_without_touching_evidence(self):
        self.add(uid=101,assignee=None)
        self.db.execute("""UPDATE user_channel_bindings SET active=0
            WHERE account_id='mail_b' AND user_id='usr_b'""")
        self.assertEqual(REVIEW.list_assigned(self.db,"usr_b"),[])
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM email_account_inbound_review").fetchone()[0],1)

    def test_inactive_user_never_sees_legacy_unassigned_item(self):
        self.add(uid=101,assignee=None)
        self.db.execute(
            "UPDATE crm_users SET status='suspended' WHERE id='usr_b'")
        self.assertEqual(REVIEW.list_assigned(self.db,"usr_b"),[])

    def test_no_auto_link_status_or_send_side_effects_from_readonly_listing(self):
        self.add(uid=101,assignee=None)
        before=self.db.execute(
            "SELECT status FROM customers WHERE id='C-b'").fetchone()[0]
        self.assertEqual(len(REVIEW.list_assigned(self.db,"usr_b")),1)
        self.assertEqual(self.db.execute(
            "SELECT status FROM customers WHERE id='C-b'").fetchone()[0],before)
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM events WHERE direction='in'").fetchone()[0],0)
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM email_inbound").fetchone()[0],0)

if __name__=="__main__":
    unittest.main()
