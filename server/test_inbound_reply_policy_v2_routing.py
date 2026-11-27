import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

os.environ["CRM_TEST_MODE"] = "1"

import db
from db import IdGen
from importers import common as C
import inbound_reply_task_service as IRT


class TestInboundReplyPolicyV2Routing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = sqlite3.connect(os.path.join(self.tmp.name, "crm.db"))
        self.conn.row_factory = sqlite3.Row
        db.init_db(self.conn)
        self.conn.execute(
            "INSERT INTO customers(id,name,status,created_at,updated_at) VALUES(?,?,?,?,?)",
            ("CUS-X", "Routing Test", "跟进中", "2026-10-01 00:00:00", "2026-10-01 00:00:00"),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def add_reply(self, at, subject, body):
        eid = C.add_event(
            self.conn, IdGen(self.conn, "events", "EVT"), "CUS-X",
            channel="email", direction="in", event_type="客户回复",
            occurred_at_bj=at, subject=subject, body=body, source="test",
        )
        self.conn.commit()
        return eid

    def human_route(self):
        return {
            "authoritative_candidate": False, "next_action": "human_review",
            "evidence_level": "lifecycle_fallback", "source_event_id": None,
        }

    def quote_route(self, event_id):
        return {
            "authoritative_candidate": True, "next_action": "prepare_quote",
            "evidence_level": "customer_inbound", "source_event_id": event_id,
        }

    @patch.object(IRT.POLICY_V2_REPLY_ROUTER, "route_customer")
    def test_new_reply_reroutes_existing_review_task_and_refreshes_source_event(self, route):
        old_event = self.add_reply("2026-12-01 10:00:00", "hello", "We are evaluating.")
        route.return_value = self.human_route()
        first = IRT.ensure_reply_review_task(
            self.conn, "CUS-X", reply_event_id=old_event, channel="email",
            subject="hello", body="We are evaluating.", reply_at_bj="2026-12-01 10:00:00",
        )
        self.conn.commit()
        task_id = first["id"]

        new_event = self.add_reply(
            "2026-12-01 11:00:00", "rates", "Please send us a quotation for HALS 770."
        )
        route.return_value = self.quote_route(new_event)
        second = IRT.ensure_reply_review_task(
            self.conn, "CUS-X", reply_event_id=new_event, channel="email",
            subject="rates", body="Please send us a quotation for HALS 770.",
            reply_at_bj="2026-12-01 11:00:00",
        )
        self.conn.commit()

        self.assertEqual(second["id"], task_id)
        self.assertTrue(second["updated"])
        row = self.conn.execute(
            "SELECT event_id,source_event_id,task_type,processing_state FROM tasks WHERE id=?",
            (task_id,),
        ).fetchone()
        self.assertEqual(row["event_id"], new_event)
        self.assertEqual(row["source_event_id"], new_event)
        self.assertEqual(row["task_type"], "reply_prepare_quote")
        self.assertEqual(row["processing_state"], "idle")

    @patch.object(IRT.POLICY_V2_REPLY_ROUTER, "route_customer")
    def test_awaiting_approval_reply_task_is_not_reused_for_new_reply(self, route):
        old_event = self.add_reply("2026-12-02 10:00:00", "hello", "Please review.")
        route.return_value = self.human_route()
        first = IRT.ensure_reply_review_task(
            self.conn, "CUS-X", reply_event_id=old_event, channel="email",
            subject="hello", body="Please review.", reply_at_bj="2026-12-02 10:00:00",
        )
        self.conn.execute(
            "UPDATE tasks SET processing_state='awaiting_approval' WHERE id=?", (first["id"],)
        )
        self.conn.commit()

        new_event = self.add_reply(
            "2026-12-02 11:00:00", "quote", "Please provide your price."
        )
        route.return_value = self.quote_route(new_event)
        second = IRT.ensure_reply_review_task(
            self.conn, "CUS-X", reply_event_id=new_event, channel="email",
            subject="quote", body="Please provide your price.", reply_at_bj="2026-12-02 11:00:00",
        )
        self.conn.commit()

        self.assertNotEqual(second["id"], first["id"])
        old = self.conn.execute("SELECT processing_state,event_id FROM tasks WHERE id=?", (first["id"],)).fetchone()
        new = self.conn.execute("SELECT task_type,source_event_id FROM tasks WHERE id=?", (second["id"],)).fetchone()
        self.assertEqual(old["processing_state"], "awaiting_approval")
        self.assertEqual(old["event_id"], old_event)
        self.assertEqual(new["task_type"], "reply_prepare_quote")
        self.assertEqual(new["source_event_id"], new_event)


if __name__ == "__main__":
    unittest.main()
