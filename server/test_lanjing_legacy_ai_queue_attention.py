"""Old non-AI durable schedules must be visible but never mutated by reads."""
import os
import tempfile
import unittest
from unittest.mock import patch

import db
import router_email as ROUTER
import email_outbox_service as EOS


class LegacyAIQueueAttentionTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="legacy-ai-queue-",suffix=".db")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(self.path) and os.unlink(self.path))
        c=db.get_conn(self.path)
        db.init_db(c)
        c.execute("""INSERT INTO customers(id,name,status,created_at,updated_at)
            VALUES('CUS-LEGACY','Synthetic Buyer','待开发','now','now')""")
        for eid, status, provider, broker in [
            ("EML-OLD-SCHED","scheduled","verified_retained_contact_template","durable-1"),
            ("EML-OLD-REVIEW","awaiting_approval","reviewable_legacy_evidence_template",None),
            ("EML-NEW-SCHED","scheduled","codex","durable-2"),
            ("EML-NEW-REVIEW","awaiting_approval","http",None),
        ]:
            c.execute("""INSERT INTO email_outbox(
                id,customer_id,status,approval_status,ai_provider,
                email_mcp_msgid,send_at_beijing,created_at,updated_at
            ) VALUES(?,?,?,'awaiting_approval',?,?,'2099-01-01 09:00','now','now')""",
                (eid,"CUS-LEGACY",status,provider,broker))
        c.commit();c.close()

    def _open(self):
        return db.get_conn(self.path)

    def test_approval_projection_and_attention_are_read_only(self):
        with patch.object(ROUTER,"get_conn",side_effect=self._open), \
             patch.object(ROUTER.LBC,"PUBLIC_BRAND","lanjing"), \
             patch.object(EOS.LBC,"PUBLIC_BRAND","lanjing"):
            approval=ROUTER.list_email_approvals(sent_history_limit=0)
            attention=ROUTER.attention_center(limit=50)
            approval_again=ROUTER.list_email_approvals(sent_history_limit=0)
        self.assertEqual(approval["counts"]["legacy_ai_scheduled"],0)
        self.assertEqual(approval["counts"]["legacy_ai_review"],0)
        self.assertEqual(approval_again["counts"],approval["counts"])
        statuses={r["id"]:r for r in approval["items"]}
        self.assertFalse(statuses["EML-OLD-SCHED"]["legacy_ai_durable_schedule"])
        self.assertFalse(statuses["EML-OLD-REVIEW"]["ai_origin_blocked"])
        self.assertFalse(statuses["EML-NEW-SCHED"]["legacy_ai_durable_schedule"])
        self.assertFalse(statuses["EML-NEW-REVIEW"]["ai_origin_blocked"])
        issues={x["key"]:x for x in attention["items"]
                if x.get("legacy_ai_origin")}
        self.assertEqual(issues,{})
        with self._open() as c:
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE status='scheduled'"
            ).fetchone()[0],2)

    def test_flag_disappears_when_broker_state_changes(self):
        with self._open() as c:
            c.execute("UPDATE email_outbox SET status='cancelled' WHERE id='EML-OLD-SCHED'")
            c.commit()
        with patch.object(ROUTER,"get_conn",side_effect=self._open), \
             patch.object(ROUTER.LBC,"PUBLIC_BRAND","lanjing"), \
             patch.object(EOS.LBC,"PUBLIC_BRAND","lanjing"):
            review=ROUTER.list_email_approvals(sent_history_limit=0)
            queue=ROUTER.attention_center(limit=50)
        self.assertEqual(review["counts"]["legacy_ai_scheduled"],0)
        self.assertFalse(any(x.get("ref_id")=="EML-OLD-SCHED"
                             for x in queue["items"]))


if __name__=="__main__":
    unittest.main()
